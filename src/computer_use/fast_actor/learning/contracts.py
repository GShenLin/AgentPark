"""Planning and opt-in boundaries. A reviewer can propose sensors, never choose a device action."""
from __future__ import annotations

from collections.abc import Iterable
from typing import Literal

from pydantic import Field, model_validator

from ...realtime.policy import Contract
from ...realtime.resource_signal import Resource
from ...realtime.visual_pattern import Design
from ..limitation_memory import limitation_identity


class PublicGuide(Contract):
    """Optional, separate authorization for following public references by indexed topic."""
    title: str = Field(min_length=1, max_length=100, description='Public game title only. No task or screen text.')
    lookups: int = Field(ge=1, description='Maximum additional public topic searches across the run.')

    @model_validator(mode='after')
    def valid(self):
        if not self.title.strip() or not self.title.isprintable():
            raise ValueError('A public title must be printable and non-empty.')
        return self


class LearningOptions(Contract):
    teachings: list[str] = Field(default_factory=list, description=(
        'Player-reported mechanics or corrections from between runs for this application. '
        'Forward as hypotheses even if already mentioned in the goal. Never include unrelated chat.'))
    resource: Resource | None = None
    public_questions: list[str] = Field(default_factory=list, max_length=12, description=(
        'Pre-authorized PUBLIC guide queries. The reviewer can select a question number only.'))
    public_guide: PublicGuide | None = Field(default=None, description=(
        'Only with permission for public guide follow-ups. The planner may choose numbered entries from '
        'a separate index of cited answers seeded by public_questions. No private gameplay text in queries.'))
    rounds: int = Field(default=1, ge=1, description='Maximum attempts including the first.')
    round_sec: int | None = Field(default=None, ge=5, description='Optional input time limit for each individual attempt.')
    trace_frames: bool = Field(default=False, description=(
        'Opt-in local diagnostic trace of sampled Episode frames and dispatched input edges for post-hoc verification. '
        'Disabled by default; bounded and kept local to this application run_root.'))

    @model_validator(mode='after')
    def valid(self):
        if any(not note.strip() for note in self.teachings):
            raise ValueError('Player teaching must be non-empty.')
        if any(not q.strip() for q in self.public_questions):
            raise ValueError('Public questions must be non-empty.')
        if self.public_guide and not self.public_questions:
            raise ValueError('Public follow-ups require explicit seed questions.')
        if len(set(self.public_questions)) != len(self.public_questions):
            raise ValueError('Repeated research question.')
        return self


class Crossing(Contract):
    place: str = Field(min_length=1, max_length=80)
    milestone: str = Field(min_length=1, max_length=100)
    attribution: Literal['player', 'mixed', 'agent', 'unknown'] = 'unknown'


class Travel(Contract):
    """Observed transitions within an attempt. No inference of adjacency between attempts."""
    path: list[Crossing] = Field(min_length=1, max_length=24)


class Stage(Contract):
    objective: str = Field(min_length=1, max_length=240)
    tactic: str = Field(min_length=1, max_length=320)
    verify: str = Field(min_length=1, max_length=240)
    abandon_if: str = Field(min_length=1, max_length=240)


class Prerequisite(Contract):
    place: str = Field(max_length=80)
    limitation: str = Field(min_length=1, max_length=100)
    evidence: str = Field(max_length=180)


def dedupe_prerequisites(
    items: Iterable[Prerequisite],
    *,
    limit: int | None = None,
) -> list[Prerequisite]:
    """Keep the latest valid entry for each distinct (place, limitation) key in recency order."""
    ordered: dict[tuple[str, str], Prerequisite] = {}
    for item in items:
        key = limitation_identity(item.place, item.limitation)
        if key is None:
            continue
        prior = ordered.pop(key, None)
        if prior is not None and not item.evidence.strip() and prior.evidence.strip():
            item = item.model_copy(update={'evidence': prior.evidence})
        ordered[key] = item
    result = list(ordered.values())
    if limit is not None:
        return result[-limit:] if limit > 0 else []
    return result


class Encounter(Contract):
    actor: str = Field(min_length=1, max_length=64)
    first: int = Field(ge=0, description='Shown frame where the motion starts.')
    last: int = Field(ge=0, description='Shown later frame of contact, miss or loss of sight.')
    sequence: str = Field(min_length=1, max_length=240)
    result: Literal['contact', 'miss', 'unclear']
    confidence: Literal['weak', 'clear']

    @model_validator(mode='after')
    def valid(self):
        if self.first >= self.last:
            raise ValueError(
                f'A sequence requires distinct, ordered evidence frames '
                f'(got first={self.first}, last={self.last}; MUST satisfy first < last '
                f'using two DIFFERENT displayed_frame_ids, or omit single-frame events from encounters).'
            )
        return self


DebriefOutcome = Literal['defeat', 'voluntary_release', 'checkpoint', 'advancing', 'obstructed', 'uncertain']
TerminalState = Literal[
    'visible_defeat',
    'voluntary_release',
    'ongoing_or_cutoff',
    'ambiguous',
    'checkpoint_or_progress',
    'obstructed',
]
TerminalEvidenceSource = Literal['displayed_frame', 'actor_claim_only', 'telemetry_only', 'none']

_OUTCOME_TERMINAL_STATES: dict[str, frozenset[str]] = {
    'defeat': frozenset({'visible_defeat'}),
    'voluntary_release': frozenset({'voluntary_release'}),
    'checkpoint': frozenset({'checkpoint_or_progress', 'voluntary_release'}),
    'advancing': frozenset({'checkpoint_or_progress', 'voluntary_release', 'ongoing_or_cutoff'}),
    'obstructed': frozenset({'obstructed', 'voluntary_release', 'ongoing_or_cutoff'}),
    'uncertain': frozenset({'ongoing_or_cutoff', 'ambiguous', 'voluntary_release'}),
}


class TerminalEvidence(Contract):
    """Structured grounding for how the attempt ended in the supplied frames."""
    state: TerminalState = Field(description='Observed end-of-clip state from displayed frames only.')
    source: TerminalEvidenceSource = Field(description='Evidence source: displayed_frame, actor_claim_only, telemetry_only, or none.')
    frame: int | None = Field(ge=0, description='Displayed frame ID when source="displayed_frame", else null.')
    visible_fact: str = Field(min_length=1, max_length=200, description='Direct visual fact from cited frame or why no end state is visible.')

    @model_validator(mode='after')
    def valid(self):
        if not self.visible_fact.strip():
            raise ValueError('terminal_evidence.visible_fact must be non-empty.')
        if self.source == 'displayed_frame':
            if self.frame is None:
                raise ValueError('terminal_evidence.frame is required when source="displayed_frame".')
        elif self.frame is not None:
            raise ValueError(
                f'terminal_evidence.frame must be null when source="{self.source}" '
                '(only source="displayed_frame" may cite a displayed frame).'
            )
        if self.state == 'visible_defeat' and self.source != 'displayed_frame':
            raise ValueError(
                'terminal_evidence.state="visible_defeat" requires source="displayed_frame" '
                'citing a displayed frame directly showing defeat; Actor claims or telemetry alone never prove defeat.'
            )
        return self


def validate_terminal_outcome(outcome: str, terminal: TerminalEvidence) -> None:
    """Enforce strict consistency between debrief outcome and structured terminal evidence."""
    if outcome == 'defeat':
        if terminal.state != 'visible_defeat' or terminal.source != 'displayed_frame' or terminal.frame is None:
            raise ValueError(
                'outcome="defeat" requires terminal_evidence.state="visible_defeat" with '
                'source="displayed_frame" citing a displayed frame; use outcome="uncertain" for '
                'ongoing/cutoff/ambiguous/Actor-claimed endings or outcome="voluntary_release" for intentional review releases.'
            )
        return
    if terminal.state == 'visible_defeat':
        raise ValueError(
            f'terminal_evidence.state="visible_defeat" requires outcome="defeat", got "{outcome}".'
        )
    if terminal.source == 'actor_claim_only' and outcome != 'uncertain':
        raise ValueError(
            f'terminal_evidence.source="actor_claim_only" cannot certify outcome="{outcome}"; '
            'Actor claims alone never substitute for visual review evidence. Use outcome="uncertain".'
        )
    if terminal.state == 'ambiguous' and outcome != 'uncertain':
        raise ValueError(
            f'terminal_evidence.state="ambiguous" requires outcome="uncertain", got "{outcome}".'
        )
    if outcome in ('checkpoint', 'advancing', 'obstructed') and terminal.source != 'displayed_frame':
        raise ValueError(
            f'outcome="{outcome}" requires terminal_evidence.source="displayed_frame" citing a displayed frame.'
        )
    allowed_states = _OUTCOME_TERMINAL_STATES.get(outcome, frozenset())
    if terminal.state not in allowed_states:
        raise ValueError(
            f'Inconsistent outcome="{outcome}" with terminal_evidence.state="{terminal.state}". '
            f'Allowed terminal_evidence.state values for "{outcome}": {sorted(allowed_states)}.'
        )


def verify_debrief_memory_admission(debrief: Debrief, *, frames: set[int] | None = None) -> None:
    """Verify a newly reviewed debrief carries grounded terminal evidence before memory admission."""
    if debrief.terminal_evidence is None:
        raise ValueError('Memory admission requires structured terminal_evidence on newly reviewed debriefs.')
    validate_terminal_outcome(debrief.outcome, debrief.terminal_evidence)
    if frames is not None:
        if debrief.evidence_frame not in frames:
            raise ValueError(
                f'Memory admission rejected: evidence_frame={debrief.evidence_frame} is not in recorded episode frames.'
            )
        if debrief.terminal_evidence.frame is not None and debrief.terminal_evidence.frame not in frames:
            raise ValueError(
                f'Memory admission rejected: terminal_evidence.frame={debrief.terminal_evidence.frame} '
                'is not in recorded episode frames.'
            )


class Debrief(Contract):
    outcome: DebriefOutcome
    evidence_frame: int = Field(ge=0)
    evidence: str = Field(min_length=1, max_length=320)
    hypothesis: str = Field(min_length=1, max_length=360)
    uncertainty: str = Field(max_length=280)
    encounters: list[Encounter] = Field(max_length=8)
    change: str = Field(max_length=280, description='Specific change for next trial, empty if none.')
    plan: Stage
    designs: list[Design]
    public_question: int | None = Field(ge=0)
    resume: bool = Field(description='Useful new experiment or verified continuation within the authorized objective.')
    terminal_evidence: TerminalEvidence | None = None

    @model_validator(mode='after')
    def valid_terminal_evidence(self):
        if self.terminal_evidence is not None:
            validate_terminal_outcome(self.outcome, self.terminal_evidence)
        return self

    def check(self, frames: set[int], questions: set[int], *, require_terminal_evidence: bool = False):
        if require_terminal_evidence and self.terminal_evidence is None:
            raise ValueError('Review requires structured terminal_evidence.')
        if self.terminal_evidence is not None:
            validate_terminal_outcome(self.outcome, self.terminal_evidence)
        bad: list[tuple[str, int]] = []
        if self.evidence_frame not in frames:
            bad.append(('evidence_frame', self.evidence_frame))
        if self.terminal_evidence is not None and self.terminal_evidence.frame is not None:
            if self.terminal_evidence.frame not in frames:
                bad.append(('terminal_evidence.frame', self.terminal_evidence.frame))
        for i, item in enumerate(self.encounters):
            if item.first not in frames:
                bad.append((f'encounters[{i}].first', item.first))
            if item.last not in frames:
                bad.append((f'encounters[{i}].last', item.last))
        for i, item in enumerate(self.designs):
            if item.example not in frames:
                bad.append((f'designs[{i}].example', item.example))
            if item.contact not in frames:
                bad.append((f'designs[{i}].contact', item.contact))
        if bad:
            displayed = sorted(frames)
            invalid = sorted({val for _, val in bad})
            details = [f'{field}={val}' for field, val in bad[:6]]
            raise ValueError(
                f'Review cites frames not supplied to the reviewer. Invalid={invalid}: {", ".join(details)}. '
                f'ONLY use displayed_frame_ids={displayed} (or omit optional encounter/design items).'
            )
        if self.public_question is not None and self.public_question not in questions:
            raise ValueError(
                f'Review selected an unknown or already researched question. '
                f'Allowed public_question={sorted(questions)} or null.'
            )
        if self.resume and not self.change.strip():
            raise ValueError('A new attempt requires a concrete experiment.')
