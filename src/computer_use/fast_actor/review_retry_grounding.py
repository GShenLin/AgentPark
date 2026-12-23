"""Trusted structured grounding diagnostics for visual review retries (never echoes raw exceptions)."""
from __future__ import annotations

import re
from typing import Any

from .review_retry_diagnostics import match_known_validator_message
from .review_retry_schema import parse_json_object

_STRIKE_CONFLICT_ITEM_RE = re.compile(
    r'false_alarms frame (\d+) \(move=(\d+), predicted_contact_ms=(-?\d+), error_ms=([+-]?\d+)\) '
    r'contradicts strikes\[(\d+)\] \(move=(\d+), windup=(\d+), contact=(\d+), contact_ms=(-?\d+), segment=(\d+)\)'
)
_DISPLAYED_IDS_IN_MSG_RE = re.compile(r'displayed_frame_ids=\[(\d+(?:,\s*\d+)*)\]')


def _format_int_list(values: list[int], *, max_items: int = 36) -> str:
    if len(values) <= max_items:
        return f'[{", ".join(str(v) for v in values)}]'
    shown = ', '.join(str(v) for v in values[:max_items])
    return f'[{shown}, +{len(values) - max_items} more ({len(values)} total)]'


def _extract_displayed_frames(prompt_obj: dict[str, Any] | None) -> list[int]:
    if not isinstance(prompt_obj, dict):
        return []
    raw = prompt_obj.get('displayed_frame_ids')
    if not isinstance(raw, list):
        return []
    return sorted({x for x in raw if isinstance(x, int) and not isinstance(x, bool)})


def _collect_undisplayed_citations(draft: dict[str, Any] | None, displayed: set[int]) -> list[tuple[str, int]]:
    if not isinstance(draft, dict) or not displayed:
        return []
    bad: list[tuple[str, int]] = []

    def check(field: str, val: Any) -> None:
        if isinstance(val, int) and not isinstance(val, bool) and val not in displayed:
            bad.append((field, val))

    check('evidence_frame', draft.get('evidence_frame'))
    te = draft.get('terminal_evidence')
    if isinstance(te, dict):
        check('terminal_evidence.frame', te.get('frame'))
    for key, start_k, end_k in (
        ('encounters', 'first', 'last'),
        ('designs', 'example', 'contact'),
        ('strikes', 'windup', 'contact'),
    ):
        items = draft.get(key)
        if isinstance(items, list):
            for idx, item in enumerate(items):
                if isinstance(item, dict):
                    check(f'{key}[{idx}].{start_k}', item.get(start_k))
                    check(f'{key}[{idx}].{end_k}', item.get(end_k))
    alarms = draft.get('false_alarms')
    if isinstance(alarms, list):
        for idx, val in enumerate(alarms):
            check(f'false_alarms[{idx}]', val)
    return bad


def _format_goal_grounding(
    name: str,
    msg: str,
    prompt_obj: dict[str, Any] | None,
    draft: dict[str, Any] | None,
) -> str | None:
    if not isinstance(prompt_obj, dict):
        return None
    raw_sources = prompt_obj.get('evidence_sources')
    allowed_ids = [
        str(src['source_id'])
        for src in (raw_sources if isinstance(raw_sources, list) else [])
        if isinstance(src, dict) and isinstance(src.get('source_id'), str)
    ]
    final_id = prompt_obj.get('final_source_id') if isinstance(prompt_obj.get('final_source_id'), str) else None
    if not allowed_ids and not final_id:
        return None
    allowed_set = set(allowed_ids)
    allowed_text = f'[{", ".join(repr(s) for s in allowed_ids[:8])}]' if allowed_ids else 'supplied evidence_sources'

    # Prefer direct structured inspection of `draft` against trusted `prompt_obj` so wording changes
    # in GoalAssessment.check never degrade retry guidance or leak unknown source_id strings.
    invalid_indices: list[int] = []
    missing_final = False
    if name == 'verify_goal_completion' and isinstance(draft, dict) and isinstance(draft.get('cited_sources'), list):
        cited = draft['cited_sources']
        invalid_indices = [idx for idx, src in enumerate(cited) if not isinstance(src, str) or src not in allowed_set]
        missing_final = bool(final_id and draft.get('verdict') == 'satisfied' and final_id not in cited)

    is_unknown_msg = msg.startswith((
        'Goal verification cited unknown source_id(s):',
        'Invalid cited_sources at ',
    ))
    is_stale_msg = msg.startswith((
        'A satisfied verdict must cite the unique post-release final evidence source',
        'Invalid cited_sources: a satisfied verdict must cite ',
    ))

    if invalid_indices or is_unknown_msg:
        if invalid_indices:
            shown = ', '.join(f'cited_sources[{i}]' for i in invalid_indices[:6])
            more = f' (+{len(invalid_indices) - 6} more)' if len(invalid_indices) > 6 else ''
            where = f'at {shown}{more}'
        else:
            where = 'with unknown source_id value(s)'
        final_note = (
            f' verdict="satisfied" MUST cite the unique post-release final evidence source "{final_id}" '
            '(historical context frames alone cannot certify completion).'
            if final_id else ''
        )
        return (
            f'Invalid cited_sources {where}: source_id is not present in evidence_sources. '
            f'Cite ONLY exact source_id values from evidence_sources={allowed_text}.{final_note}'
        )

    if missing_final or is_stale_msg:
        target = f'"{final_id}"' if final_id else 'the unique post-release final evidence source'
        return (
            f'verdict="satisfied" requires cited_sources to include {target}; '
            f'historical context frames alone cannot certify completion (allowed evidence_sources={allowed_text}).'
        )
    return None


def format_grounding_error(
    name: str,
    exc: ValueError,
    *,
    prompt_text: str,
    previous_arguments: str | None,
) -> str:
    """Construct a strictly bounded, trusted grounding diagnostic without echoing raw `str(exc)`."""
    msg = str(exc or '').strip()
    prompt_obj = parse_json_object(prompt_text)
    draft = parse_json_object(previous_arguments)

    goal_msg = _format_goal_grounding(name, msg, prompt_obj, draft)
    if goal_msg is not None:
        return goal_msg

    if msg == 'A new attempt requires a concrete experiment.':
        return 'A new attempt requires a concrete experiment.'
    if msg == 'Review requires structured terminal_evidence.':
        return 'Review requires structured terminal_evidence.'

    matched_validator = match_known_validator_message(msg)
    if matched_validator is not None:
        return matched_validator

    displayed = _extract_displayed_frames(prompt_obj)
    if not displayed and msg.startswith((
        'Review cites frames not supplied',
        'Review cites undisplayed frames.',
        'Incident review cites undisplayed frames.',
    )):
        m_ids = _DISPLAYED_IDS_IN_MSG_RE.search(msg)
        if m_ids:
            displayed = sorted({int(tok) for tok in m_ids.group(1).split(',') if tok.strip().isdigit()})
    displayed_set = set(displayed)
    displayed_str = _format_int_list(displayed) if displayed else 'supplied displayed_frame_ids'

    if msg.startswith((
        'Review cites frames not supplied',
        'Review cites undisplayed frames.',
        'Incident review cites undisplayed frames.',
    )):
        bad = _collect_undisplayed_citations(draft, displayed_set)
        if bad:
            invalid_ids = sorted({val for _, val in bad})
            invalid_str = _format_int_list(invalid_ids, max_items=6)
            shown = ', '.join(f'{field}={val}' for field, val in bad[:6])
            remaining = len(bad) - min(len(bad), 6)
            if remaining > 0:
                extra_fields = list(dict.fromkeys(field.split('[')[0] for field, _ in bad[6:]))
                scope = f' in {", ".join(extra_fields[:4])}' if extra_fields else ''
                detail = f'{len(bad)} invalid citations: {shown}, +{remaining} more{scope}'
            else:
                noun = 'citation' if len(bad) == 1 else 'citations'
                detail = f'{len(bad)} invalid {noun}: {shown}'
            return (
                f'Review cites undisplayed frames. Invalid={invalid_str} ({detail}). '
                f'ONLY use displayed_frame_ids={displayed_str} (or omit optional items).'
            )
        return f'Review cites undisplayed frames. ONLY use displayed_frame_ids={displayed_str} (or omit optional items).'

    if msg.startswith('Review has non-ordered strike frames:'):
        bad_strikes: list[str] = []
        strikes = draft.get('strikes') if isinstance(draft, dict) else None
        if isinstance(strikes, list):
            for idx, item in enumerate(strikes):
                if isinstance(item, dict):
                    w, c = item.get('windup'), item.get('contact')
                    if isinstance(w, int) and isinstance(c, int) and not isinstance(w, bool) and not isinstance(c, bool) and w >= c:
                        bad_strikes.append(f'strikes[{idx}] (windup={w}, contact={c}; MUST satisfy windup < contact)')
        if bad_strikes:
            shown = '; '.join(bad_strikes[:6])
            more = f'; +{len(bad_strikes) - 6} more' if len(bad_strikes) > 6 else ''
            return (
                f'Review has non-ordered strike frames ({len(bad_strikes)} total): {shown}{more}. '
                f'ONLY use two DIFFERENT displayed_frame_ids={displayed_str} with windup < contact (or set strikes=[]).'
            )
        return f'Review has non-ordered strike frames. ONLY use two DIFFERENT displayed_frame_ids={displayed_str} with windup < contact.'

    if msg.startswith('Review cited non-candidate false_alarms='):
        raw_cands = prompt_obj.get('candidate_phases') if isinstance(prompt_obj, dict) else None
        cand_frames = sorted({
            item['frame']
            for item in (raw_cands if isinstance(raw_cands, list) else [])
            if isinstance(item, dict) and isinstance(item.get('frame'), int) and not isinstance(item.get('frame'), bool)
        })
        cand_set = set(cand_frames)
        alarms = draft.get('false_alarms') if isinstance(draft, dict) and isinstance(draft.get('false_alarms'), list) else []
        bad_alarms = sorted({x for x in alarms if isinstance(x, int) and not isinstance(x, bool) and x not in cand_set})
        bad_str = _format_int_list(bad_alarms, max_items=6) if bad_alarms else 'invalid entries'
        return (
            f'Review cited non-candidate false_alarms ({bad_str}). '
            f'Allowed candidate frames={_format_int_list(cand_frames)} (or []).'
        )

    if msg.startswith('Review proposed designs when no discrete loss frame is displayed'):
        return 'Review proposed designs when no discrete loss frame is displayed; set designs=[].'

    if msg.startswith('Review design contact must be a displayed loss frame'):
        raw_losses = prompt_obj.get('timed_losses') if isinstance(prompt_obj, dict) else None
        loss_frames = sorted({
            item['frame']
            for item in (raw_losses if isinstance(raw_losses, list) else [])
            if isinstance(item, dict) and item.get('decline_from') is None
            and isinstance(item.get('frame'), int) and not isinstance(item.get('frame'), bool)
            and (not displayed_set or item['frame'] in displayed_set)
        })
        designs = draft.get('designs') if isinstance(draft, dict) and isinstance(draft.get('designs'), list) else []
        bad_contacts = [
            f'designs[{i}].contact={item["contact"]}'
            for i, item in enumerate(designs)
            if isinstance(item, dict) and isinstance(item.get('contact'), int) and not isinstance(item.get('contact'), bool)
            and item['contact'] not in set(loss_frames)
        ]
        shown = ', '.join(bad_contacts[:6]) + (f', +{len(bad_contacts) - 6} more' if len(bad_contacts) > 6 else '')
        detail = f' ({shown})' if bad_contacts else ''
        return (
            f'Review design contact must be a displayed loss frame{detail}. '
            f'Allowed loss contact frames={_format_int_list(loss_frames)} (or set designs=[]).'
        )

    if msg.startswith('Contradictory strike and false_alarms labels:'):
        matches = _STRIKE_CONFLICT_ITEM_RE.findall(msg)
        if matches:
            parts = [
                f'false_alarms frame {m[0]} (move={m[1]}, predicted_contact_ms={m[2]}, error_ms={m[3]}) '
                f'contradicts strikes[{m[4]}] (move={m[5]}, windup={m[6]}, contact={m[7]}, contact_ms={m[8]}, segment={m[9]})'
                for m in matches[:4]
            ]
            more = f'; +{len(matches) - 4} more conflicts' if len(matches) > 4 else ''
            return (
                f'Contradictory strike and false_alarms labels: {"; ".join(parts)}{more}. '
                'Resolve each conflict by removing the frame from false_alarms OR revising/omitting the conflicting strikes[] entry.'
            )
        return (
            'Contradictory strike and false_alarms labels. '
            'Resolve each conflict by removing the frame from false_alarms OR revising/omitting the conflicting strikes[] entry.'
        )

    if msg.startswith('Review selected an unknown or already researched question.'):
        raw_q = prompt_obj.get('public_questions') if isinstance(prompt_obj, dict) else None
        q_ids = sorted({
            int(k) for k in (raw_q.keys() if isinstance(raw_q, dict) else ())
            if isinstance(k, int) or (isinstance(k, str) and k.isdigit())
        })
        return f'Review selected an unknown or already researched public_question. Allowed public_question={_format_int_list(q_ids)} or null.'

    return f'Previous "{name}" output failed grounding validation against the supplied evidence.'
