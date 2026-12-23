"""Compact ordered-frame schema constraints and strict local evidence checks for reviews."""
from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from copy import deepcopy
from typing import NoReturn

from .strike_conflicts import refutable_forecasts_by_frame, strike_false_alarm_conflicts
from .strike_timing import resolve_strike_contact_ms


def ordered_frame_boxes(
    starts: Sequence[int],
    ends: Sequence[int],
) -> list[tuple[list[int], list[int]]]:
    """Partition {(s, e) : s in starts, e in ends, s < e} into disjoint ordered boxes.

    Uses a balanced divide-and-conquer split on the smaller side so:
    - every box satisfies max(start_box) < min(end_box),
    - every valid pair belongs to exactly one box (and zero equal/reversed pairs match),
    - branch count is at most min(|valid_starts|, |valid_ends|) <= n - 1,
    - total integer enum entries scale as O(n log n) instead of O(n^2).
    """
    valid_starts = sorted(set(starts))
    valid_ends = sorted(set(ends))
    if not valid_starts or not valid_ends:
        return []
    valid_starts = [s for s in valid_starts if s < valid_ends[-1]]
    if not valid_starts:
        return []
    valid_ends = [e for e in valid_ends if e > valid_starts[0]]
    if not valid_ends:
        return []
    if valid_starts[-1] < valid_ends[0]:
        return [(valid_starts, valid_ends)]
    if len(valid_ends) <= len(valid_starts):
        pivot = valid_ends[len(valid_ends) // 2]
    else:
        pivot = valid_starts[len(valid_starts) // 2]
    s_lo = [s for s in valid_starts if s < pivot]
    s_hi = [s for s in valid_starts if s >= pivot]
    e_lo = [e for e in valid_ends if e < pivot]
    e_hi = [e for e in valid_ends if e >= pivot]
    boxes = ordered_frame_boxes(s_lo, e_lo)
    if s_lo and e_hi:
        boxes.append((s_lo, e_hi))
    boxes.extend(ordered_frame_boxes(s_hi, e_hi))
    return boxes


def _is_standalone_ref(node: object) -> bool:
    return isinstance(node, dict) and list(node) == ['$ref']


def constrain_ordered_frame_pair(
    schema: dict,
    array_key: str,
    def_name: str,
    start_key: str,
    end_key: str,
    allowed_starts: Sequence[int],
    allowed_ends: Sequence[int],
    *,
    fallback_starts: Sequence[int],
    fallback_ends: Sequence[int],
) -> None:
    """Enforce strictly ordered displayed frame pairs on a review array item definition."""
    definitions = schema.get('$defs', {})
    if def_name not in definitions or array_key not in schema.get('properties', {}):
        return
    defn = definitions[def_name]
    boxes = ordered_frame_boxes(allowed_starts, allowed_ends)
    if not boxes:
        schema['properties'][array_key]['maxItems'] = 0
        # Keep non-empty displayed enums so strict providers never see an empty enum array.
        defn['properties'][start_key]['enum'] = list(fallback_starts)
        defn['properties'][end_key]['enum'] = list(fallback_ends)
        return
    if len(boxes) == 1:
        defn['properties'][start_key]['enum'] = boxes[0][0]
        defn['properties'][end_key]['enum'] = boxes[0][1]
        return
    # Factor non-frame properties into $defs with standalone $refs so enums and sub-schemas
    # are not duplicated across anyOf branches.
    shared_props: dict[str, dict] = {}
    other_keys: list[str] = []
    for prop_name, prop_schema in defn['properties'].items():
        if prop_name in (start_key, end_key):
            continue
        other_keys.append(prop_name)
        if _is_standalone_ref(prop_schema):
            shared_props[prop_name] = deepcopy(prop_schema)
        else:
            ref_name = f'{def_name}_{prop_name}'
            definitions[ref_name] = deepcopy(prop_schema)
            shared_props[prop_name] = {'$ref': f'#/$defs/{ref_name}'}
    order = [start_key, end_key, *other_keys]
    branches = [
        {
            'type': 'object',
            'additionalProperties': False,
            'properties': {
                start_key: {'type': 'integer', 'enum': start_vals},
                end_key: {'type': 'integer', 'enum': end_vals},
                **{k: dict(v) for k, v in shared_props.items()},
            },
            'required': list(order),
        }
        for start_vals, end_vals in boxes
    ]
    definitions[def_name] = {'anyOf': branches}


def apply_review_evidence_constraints(
    schema: dict,
    *,
    frames: set[int],
    clip,
    candidates: Sequence[int],
    controls=None,
    move_ids=None,
) -> None:
    """Apply strict displayed-frame, ordered-pair, and proposal constraints to a review schema."""
    from .motor_learning import constrain_strikes

    displayed = sorted(frames)
    if not displayed:
        raise ValueError('At least one displayed frame is required.')
    contacts = sorted({loss.frame for loss in clip.discrete_losses} & frames)

    schema['properties']['evidence_frame']['enum'] = displayed
    constrain_strikes(schema, displayed)
    constrain_ordered_frame_pair(
        schema, 'strikes', 'Strike', 'windup', 'contact',
        displayed, displayed, fallback_starts=displayed, fallback_ends=displayed,
    )
    alarms = schema['properties']['false_alarms']
    unique_targets, _ = refutable_forecasts_by_frame(clip)
    has_forecasts = bool(getattr(clip, 'forecasts', ()))
    citable = list(dict.fromkeys(
        fr for fr in candidates
        if fr in frames and (not has_forecasts or fr in unique_targets)
    ))
    if citable:
        alarms['items']['enum'] = citable
    else:
        alarms['maxItems'] = 0
    constrain_ordered_frame_pair(
        schema, 'encounters', 'Encounter', 'first', 'last',
        displayed, displayed, fallback_starts=displayed, fallback_ends=displayed,
    )
    design_ends = [] if (clip.losses and not contacts) else (contacts if contacts else displayed)
    fallback_design_ends = contacts if contacts else displayed
    constrain_ordered_frame_pair(
        schema, 'designs', 'Design', 'example', 'contact',
        displayed, design_ends, fallback_starts=displayed, fallback_ends=fallback_design_ends,
    )

    definitions = schema['$defs']
    if 'terminal_evidence' in schema['properties']:
        schema['properties']['terminal_evidence'].pop('default', None)
        if 'terminal_evidence' not in schema['required']:
            schema['required'].append('terminal_evidence')
    if 'TerminalEvidence' in definitions:
        te = definitions['TerminalEvidence']
        frame_desc = te['properties']['frame'].get('description')
        frame_schema: dict = dict(type=['integer', 'null'], enum=[*displayed, None])
        if frame_desc:
            frame_schema['description'] = frame_desc
        te['properties']['frame'] = frame_schema
        for prop in te['properties'].values():
            prop.pop('default', None)
        te['required'] = list(te['properties'])
    if 'hook_proposals' in schema['properties']:
        schema['properties']['hook_proposals'].pop('default', None)
        if 'hook_proposals' not in schema['required']:
            schema['required'].append('hook_proposals')
    if 'HookProposal' in definitions:
        hp = definitions['HookProposal']
        for prop in hp['properties'].values():
            prop.pop('default', None)
        hp['required'] = list(hp['properties'])
    if 'counter_proposals' in schema['properties']:
        schema['properties']['counter_proposals'].pop('default', None)
        if 'counter_proposals' not in schema['required']:
            schema['required'].append('counter_proposals')
    for def_name in ('CounterProposal', 'CounterBeat'):
        if def_name in definitions:
            node = definitions[def_name]
            for prop in node['properties'].values():
                prop.pop('default', None)
            node['required'] = list(node['properties'])
    if 'CounterProposal' in definitions and 'CounterBeat' in definitions:
        if move_ids and controls:
            definitions['CounterProposal']['properties']['move_id']['enum'] = sorted(set(move_ids))
            ctrl_list = sorted(set(controls))
            definitions['CounterBeat']['properties']['control']['enum'] = ctrl_list
            definitions['CounterBeat']['properties']['companion'] = dict(type=['string', 'null'], enum=[*ctrl_list, None])
        elif move_ids is not None or controls is not None:
            schema['properties']['counter_proposals']['maxItems'] = 0


def check_review_evidence(
    *,
    frames: set[int],
    strikes: Iterable = (),
    false_alarms: Iterable[int] = (),
    designs: Iterable = (),
    clip=None,
    candidate_frames: set[int] | None = None,
    digest: str | None = None,
    on_rejection: Callable[[ValueError, list[tuple[str, str]]], None] | None = None,
) -> None:
    """Strictly verify strike ordering/grounding, false alarms, conflicts, and loss-aligned design contacts."""
    def _reject(message: str, issues: list[tuple[str, str]]) -> NoReturn:
        exc = ValueError(message)
        if on_rejection is not None:
            on_rejection(exc, issues)
        raise exc

    strike_list = list(strikes)
    alarm_list = list(false_alarms)
    displayed = sorted(frames)
    bad_frames: list[tuple[str, int]] = []
    bad_order: list[str] = []
    bad_order_issues: list[tuple[str, str]] = []
    for i, strike in enumerate(strike_list):
        if strike.windup not in frames:
            bad_frames.append((f'strikes[{i}].windup', strike.windup))
        if strike.contact not in frames:
            bad_frames.append((f'strikes[{i}].contact', strike.contact))
        if strike.windup >= strike.contact:
            bad_order.append(
                f'strikes[{i}] (got windup={strike.windup}, contact={strike.contact}; MUST satisfy windup < contact)'
            )
            bad_order_issues.append((f'strikes[{i}]', 'non_ordered_strike'))
    for i, alarm in enumerate(alarm_list):
        if alarm not in frames:
            bad_frames.append((f'false_alarms[{i}]', alarm))
    if bad_frames:
        invalid = sorted({val for _, val in bad_frames})
        details = ', '.join(f'{field}={val}' for field, val in bad_frames[:6])
        _reject(
            f'Review cites undisplayed frames. Invalid={invalid}: {details}. '
            f'ONLY use displayed_frame_ids={displayed} (or omit optional items).',
            [(field, 'undisplayed_frame') for field, _ in bad_frames],
        )
    if bad_order:
        _reject(
            f'Review has non-ordered strike frames: {"; ".join(bad_order[:6])}. '
            f'ONLY use two DIFFERENT displayed_frame_ids={displayed} with windup < contact (or set strikes=[]).',
            bad_order_issues,
        )
    if candidate_frames is not None:
        allowed_alarms = set(candidate_frames)
        if clip is not None and getattr(clip, 'forecasts', ()):
            unique_targets, _ = refutable_forecasts_by_frame(clip)
            allowed_alarms &= set(unique_targets)
        bad_alarms = sorted({alarm for alarm in alarm_list if alarm not in allowed_alarms})
        if bad_alarms:
            _reject(
                f'Review cited non-candidate false_alarms={bad_alarms}. '
                f'Allowed candidate frames={sorted(allowed_alarms)} (or []).',
                [
                    (f'false_alarms[{i}]', 'non_candidate_false_alarm')
                    for i, alarm in enumerate(alarm_list)
                    if alarm not in allowed_alarms
                ],
            )
    if clip is not None and getattr(clip, 'losses', ()):
        contacts = sorted({loss.frame for loss in clip.discrete_losses} & frames)
        design_list = list(designs)
        if design_list:
            if not contacts:
                _reject(
                    'Review proposed designs when no discrete loss frame is displayed; set designs=[].',
                    [('designs', 'no_displayed_loss_frame')],
                )
            bad_contacts = [
                f'designs[{i}].contact={design.contact}'
                for i, design in enumerate(design_list)
                if design.contact not in contacts
            ]
            if bad_contacts:
                _reject(
                    f'Review design contact must be a displayed loss frame ({", ".join(bad_contacts[:6])}). '
                    f'Allowed loss contact frames={contacts} (or set designs=[]).',
                    [
                        (f'designs[{i}].contact', 'non_loss_design_contact')
                        for i, design in enumerate(design_list)
                        if design.contact not in contacts
                    ],
                )
    if clip is not None and alarm_list and strike_list and getattr(clip, 'samples', ()) and getattr(clip, 'forecasts', ()):
        clip_digest = digest
        if clip_digest is None and all(isinstance(getattr(s, 'jpeg', None), (bytes, bytearray)) for s in clip.samples):
            from .replay import fingerprint

            clip_digest = fingerprint(clip)
        conflicts = strike_false_alarm_conflicts(clip, strike_list, alarm_list, digest=clip_digest)
        if conflicts:
            details = '; '.join(
                f'false_alarms frame {c.forecast_frame} (move={c.move}, predicted_contact_ms={c.predicted_contact_ms}, '
                f'error_ms={c.error_ms:+d}) contradicts strikes[{c.strike_index}] '
                f'(move={c.move}, windup={c.windup}, contact={c.contact}, contact_ms={c.observed_contact_ms}, segment={c.segment})'
                for c in conflicts[:4]
            )
            _reject(
                f'Contradictory strike and false_alarms labels: {details}. '
                'Re-verify against the displayed images and resolve each conflict: either remove the frame from '
                'false_alarms if it predicted that attack phase, OR revise/omit the conflicting strikes[] entry '
                '(different move, move=null, clear=false, or omit) if it was not that move.',
                [(f'strikes[{c.strike_index}]', 'strike_false_alarm_conflict') for c in conflicts],
            )
