"""Compact, verifiable per-attempt loss-input facts and prompt context deduplication."""
from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from typing import Literal

from pydantic import Field, model_validator

from ...realtime.policy import Contract
from .frame_input_evidence import find_next_press, frame_input_states
from .recording_types import Clip, Edge

MAX_STORED_LOSS_INPUT_FACTS = 6
_LEARN_ANCHOR_SLICE = 150
_LEARN_REJECTED_SLICE = 140


class LossInputFact(Contract):
    """Observed Actor/player input state at a recorded resource loss onset."""
    frame: int = Field(ge=0)
    at_ms: int = Field(ge=0)
    confirmed_ms: int = Field(ge=0)
    before: float
    after: float
    decline_from: int | None = Field(default=None, ge=0)
    policy: int | None = None
    status: Literal['held', 'released', 'unknown']
    held: list[str] = Field(default_factory=list)
    held_since: dict[str, int] = Field(default_factory=dict)
    last_release_ms: int | None = None
    recent_releases: list[tuple[str, int]] = Field(default_factory=list)
    idle_ms: int | None = None
    next_press: str | None = None
    next_press_ms: int | None = None
    next_delay_ms: int | None = None
    next_press_keys: list[str] = Field(default_factory=list)
    player_held: list[str] = Field(default_factory=list)
    camera_pan: bool = False
    uncertain: dict[str, list[str]] = Field(default_factory=dict)
    unknown_reasons: list[str] = Field(default_factory=list)

    @model_validator(mode='after')
    def check_consistency(self):
        if self.confirmed_ms < self.at_ms:
            raise ValueError('confirmed_ms must be >= at_ms.')
        if len(set(self.held)) != len(self.held) or any(not k for k in self.held):
            raise ValueError('held keys must be unique and non-empty.')
        if len(set(self.player_held)) != len(self.player_held) or any(not k for k in self.player_held):
            raise ValueError('player_held keys must be unique and non-empty.')
        if len(set(self.unknown_reasons)) != len(self.unknown_reasons) or any(not r for r in self.unknown_reasons):
            raise ValueError('unknown_reasons must be unique and non-empty.')
        if self.status == 'held':
            if not self.held or self.unknown_reasons or self.uncertain:
                raise ValueError('status="held" requires non-empty held keys and no uncertainty.')
        elif self.status == 'released':
            if self.held or self.unknown_reasons or self.uncertain:
                raise ValueError('status="released" requires empty held keys and no uncertainty.')
        else:
            if not self.unknown_reasons:
                raise ValueError('status="unknown" requires at least one unknown_reasons entry.')
            if self.idle_ms is not None:
                raise ValueError('status="unknown" must not report a confirmed idle_ms.')
        if any(k not in self.held or onset < 0 or onset >= self.at_ms for k, onset in self.held_since.items()):
            raise ValueError('held_since keys must be in held with 0 <= onset_ms < at_ms.')
        if self.held and (self.idle_ms is not None or self.last_release_ms is not None or self.recent_releases):
            raise ValueError('held keys cannot coexist with idle_ms, last_release_ms, or recent_releases.')
        if self.player_held and self.idle_ms is not None:
            raise ValueError('player_held keys cannot coexist with confirmed idle_ms.')
        if self.last_release_ms is not None and (self.last_release_ms < 0 or self.last_release_ms >= self.at_ms):
            raise ValueError('last_release_ms must satisfy 0 <= last_release_ms < at_ms.')
        if self.recent_releases:
            seen_keys: set[str] = set()
            for key, rel_ms in self.recent_releases:
                if not key or key in seen_keys or key in self.held or key in self.uncertain:
                    raise ValueError('recent_releases keys must be unique, non-empty, and neither held nor uncertain.')
                if rel_ms < 0 or rel_ms >= self.at_ms:
                    raise ValueError('recent_releases timestamps must satisfy 0 <= rel_ms < at_ms.')
                seen_keys.add(key)
            max_rel = max(rel_ms for _, rel_ms in self.recent_releases)
            if self.last_release_ms != max_rel:
                raise ValueError('last_release_ms must equal max timestamp in recent_releases.')
        if self.idle_ms is not None:
            if self.last_release_ms is None or self.idle_ms != self.at_ms - self.last_release_ms or self.idle_ms <= 0:
                raise ValueError('idle_ms must equal at_ms - last_release_ms (> 0).')
        if self.next_press_ms is not None:
            if not self.next_press or self.next_delay_ms != self.next_press_ms - self.at_ms or self.next_delay_ms <= 0:
                raise ValueError('next_press_ms requires next_press and positive next_delay_ms == next_press_ms - at_ms.')
            if self.next_press_keys:
                if (self.next_press_keys[0] != self.next_press
                        or len(set(self.next_press_keys)) != len(self.next_press_keys)
                        or any(not k for k in self.next_press_keys)):
                    raise ValueError('next_press_keys must be unique, non-empty, and start with next_press.')
        elif self.next_press is not None or self.next_delay_ms is not None or self.next_press_keys:
            raise ValueError('next_press, next_delay_ms, and next_press_keys require next_press_ms.')
        for key, reasons in self.uncertain.items():
            if not key or not reasons or key in self.held:
                raise ValueError('uncertain entries must be non-empty and disjoint from held.')
            if any(reason not in self.unknown_reasons for reason in reasons):
                raise ValueError('Every uncertain reason must appear in unknown_reasons.')
        return self

    def compact(self) -> dict:
        data: dict = dict(
            frame=self.frame,
            at_ms=self.at_ms,
            confirmed_ms=self.confirmed_ms,
            before=self.before,
            after=self.after,
            status=self.status,
            held=list(self.held),
        )
        if self.decline_from is not None:
            data['decline_from'] = self.decline_from
        if self.policy is not None:
            data['policy'] = self.policy
        if self.held_since:
            data['held_since'] = dict(self.held_since)
        if self.last_release_ms is not None:
            data['last_release_ms'] = self.last_release_ms
        if self.recent_releases:
            data['recent_releases'] = [[k, t] for k, t in self.recent_releases]
        if self.idle_ms is not None:
            data['idle_ms'] = self.idle_ms
        if self.next_press_ms is not None:
            data['next_press'] = self.next_press
            data['next_press_ms'] = self.next_press_ms
            data['next_delay_ms'] = self.next_delay_ms
            if len(self.next_press_keys) > 1:
                data['next_press_keys'] = list(self.next_press_keys)
        if self.player_held:
            data['player_held'] = list(self.player_held)
        if self.camera_pan:
            data['camera_pan'] = True
        if self.uncertain:
            data['uncertain'] = {k: list(v) for k, v in self.uncertain.items()}
        if self.unknown_reasons:
            data['unknown_reasons'] = list(self.unknown_reasons)
        return data


class AttemptInputEvidence(Contract):
    """Per-attempt verified loss-input summary, strictly bound to one attempt_id."""
    attempt_id: int = Field(ge=1)
    inputs_truncated: bool = False
    losses: list[LossInputFact] = Field(default_factory=list, max_length=MAX_STORED_LOSS_INPUT_FACTS)

    @model_validator(mode='after')
    def check_consistency(self):
        if self.inputs_truncated:
            for item in self.losses:
                if item.status != 'unknown' or 'inputs_truncated' not in item.unknown_reasons or item.idle_ms is not None:
                    raise ValueError('inputs_truncated=True requires every loss to be unknown with inputs_truncated and no idle_ms.')
        return self

    def compact(self) -> dict:
        data: dict = dict(
            attempt_id=self.attempt_id,
            losses=[item.compact() for item in self.losses],
        )
        if self.inputs_truncated:
            data['inputs_truncated'] = True
        return data


def snapshot_episode_inputs(episode) -> tuple[tuple[Edge, ...] | None, bool | None]:
    """Capture the finished episode's retained full edge sequence and overflow flag alongside episode.clip()."""
    raw_edges = getattr(episode, 'edges', None)
    raw_truncated = getattr(episode, 'inputs_truncated', None)
    if raw_edges is None or not isinstance(raw_truncated, bool):
        return None, None
    try:
        edges = tuple(raw_edges)
    except TypeError:
        return None, None
    if not all(isinstance(e, Edge) for e in edges):
        return None, None
    return edges, raw_truncated


def resolve_loss_evidence_clip(
    clip: Clip,
    episode_edges: tuple[Edge, ...] | None,
    episode_truncated: bool | None,
) -> Clip:
    """Use full retained episode edges for loss evidence ONLY when clip truncation is provably frame-cropping alone."""
    if not clip.samples or not clip.inputs_truncated or episode_edges is None or episode_truncated is not False:
        return clip
    first_ms = clip.samples[0].ms
    if not any(e.ms < first_ms for e in episode_edges):
        return clip
    if tuple(e for e in episode_edges if e.ms >= first_ms) != clip.inputs:
        return clip
    return replace(clip, inputs=episode_edges, inputs_truncated=False)


def _select_losses(clip: Clip, limit: int) -> list:
    losses = list(clip.losses)
    if len(losses) <= limit:
        return losses
    discrete = [loss for loss in losses if loss.decline_from is None]
    chosen = list(discrete[-limit:])
    if len(chosen) < limit:
        chosen_ids = {id(item) for item in chosen}
        cumulative = [loss for loss in losses if id(loss) not in chosen_ids]
        chosen.extend(cumulative[-(limit - len(chosen)):])
    chosen.sort(key=lambda item: (item.at_ms, item.frame))
    return chosen


def summarize_loss_input_evidence(
    clip: Clip,
    *,
    attempt_id: int,
    limit: int = MAX_STORED_LOSS_INPUT_FACTS,
) -> AttemptInputEvidence:
    """Derive structured loss-onset input facts solely from retained Clip edges and player journal."""
    selected = _select_losses(clip, limit)
    if not selected:
        return AttemptInputEvidence(attempt_id=attempt_id, inputs_truncated=clip.inputs_truncated, losses=[])

    by_frame = {s.frame: s for s in clip.samples}
    probes = []
    policies: list[int | None] = []
    for loss in selected:
        onset = by_frame.get(loss.frame)
        # Never borrow another frame's policy when the loss onset frame itself is missing or misaligned.
        if onset is not None and onset.ms == loss.at_ms:
            policy, segment = onset.policy, onset.segment
        else:
            policy, segment = None, 0
        policies.append(policy)
        probes.append(SimpleNamespace(frame=loss.frame, ms=loss.at_ms, policy=policy, segment=segment))

    states = frame_input_states(clip, probes)

    facts: list[LossInputFact] = []
    for loss, policy, row in zip(selected, policies, states):
        next_press, next_press_ms, next_press_keys = find_next_press(clip, loss.at_ms)
        facts.append(LossInputFact(
            frame=loss.frame,
            at_ms=loss.at_ms,
            confirmed_ms=loss.confirmed_ms,
            before=loss.before,
            after=loss.after,
            decline_from=loss.decline_from,
            policy=policy,
            status=row['status'],
            held=list(row['held']),
            held_since=dict(row.get('held_since', {})),
            last_release_ms=row.get('last_release_ms'),
            recent_releases=[(k, t) for k, t in row.get('recent_releases', ())],
            idle_ms=row.get('idle_ms'),
            next_press=next_press,
            next_press_ms=next_press_ms,
            next_delay_ms=(next_press_ms - loss.at_ms) if next_press_ms is not None else None,
            next_press_keys=next_press_keys if len(next_press_keys) > 1 else [],
            player_held=list(row.get('player_held', ())),
            camera_pan=bool(row.get('camera_pan', False)),
            uncertain={k: list(v) for k, v in row.get('uncertain', {}).items()},
            unknown_reasons=list(row.get('unknown_reasons', ())),
        ))
    return AttemptInputEvidence(attempt_id=attempt_id, inputs_truncated=clip.inputs_truncated, losses=facts)


def dedupe_revised_route_for_prompt(revised: dict, prior_stage: dict | None) -> None:
    """Drop verbatim copies/slices of prior_stage.evidence from revised_route while keeping distinct plan evidence."""
    prior_ev = prior_stage.get('evidence', '') if isinstance(prior_stage, dict) else ''
    if prior_ev and revised.get('decisive_evidence') == prior_ev:
        revised.pop('decisive_evidence', None)
    refs = [text for text in (prior_ev, revised.get('decisive_evidence', '')) if text]
    if not refs:
        return
    anchor = revised.get('anchor', '')
    if anchor and any(anchor == ref or (len(anchor) == _LEARN_ANCHOR_SLICE and ref.startswith(anchor)) for ref in refs):
        revised.pop('anchor', None)
    rejected = revised.get('rejected_path', '')
    if rejected and any(
        rejected == ref or (len(rejected) == _LEARN_REJECTED_SLICE and ref.startswith(rejected))
        for ref in refs
    ):
        revised.pop('rejected_path', None)


def build_planner_plan_context(plan, latest_lesson) -> dict | None:
    """Build deduplicated historical plan context for Navigator with matching round input facts or unverified marker."""
    if plan is None:
        return None
    data = plan.model_dump()
    dedupe_revised_route_for_prompt(data, None)
    if latest_lesson is not None and plan.decisive_evidence == latest_lesson.debrief.evidence:
        ev = getattr(latest_lesson, 'input_evidence', None)
        if ev is not None and ev.attempt_id == latest_lesson.number and ev.losses:
            data['input_evidence'] = ev.compact()
        else:
            data['input_facts_status'] = 'unverified'
    elif latest_lesson is None:
        data['input_facts_status'] = 'unverified'
    return data


def plan_anchor_for_lesson(attempt_id: int, debrief) -> str:
    te = debrief.terminal_evidence
    if te is not None:
        return f'attempt {attempt_id} frame {debrief.evidence_frame} ({debrief.outcome}, {te.state})'
    return f'attempt {attempt_id} frame {debrief.evidence_frame} ({debrief.outcome})'
