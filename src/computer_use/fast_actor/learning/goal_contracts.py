"""Strict contracts for independent live-learning goal verification."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Literal

from pydantic import Field, model_validator

from ...realtime.policy import Contract
from .goal_error_format import (
    build_cited_sources_grounding_message,
    format_verification_error,
)

GoalVerdict = Literal['satisfied', 'not_met', 'unknown']
GoalVerificationStatus = Literal[
    'verified',
    'rejected',
    'unknown',
    'missing_evidence',
    'verification_failed',
    'verification_expired',
    'verification_cancelled',
    'skipped',
]
EvidenceKind = Literal['final_observation', 'episode_frame']
EvidenceRole = Literal['final_post_release', 'historical_context']
Timebase = Literal['session_ms', 'run_elapsed_ms', 'unknown']
CaptureStage = Literal[
    'post_release_refresh',
    'session_final_frame',
    'pre_control_observation',
    'mid_run_observation',
    'post_action_observation',
    'episode_sample',
]
_USER_INTERRUPT_REASONS = frozenset({'double_escape', 'hud_stop_button', 'voice_stop'})


class EvidenceValidationError(ValueError):
    """Raised when supplied visual evidence is corrupted, un-decodable, or temporally invalid."""


@dataclass(frozen=True)
class GoalVerifierSpec:
    """Explicit read-only verifier factory and descriptor bound from configured roles."""

    factory: Callable[[], Any]
    descriptor: dict[str, str] | None = None


class EvidenceSource(Contract):
    """Metadata for a single verified visible image supplied to independent goal verification."""

    source_id: str = Field(min_length=1, max_length=80)
    kind: EvidenceKind
    role: EvidenceRole
    is_final: bool
    capture_stage: CaptureStage | None = None
    frame_seq: int | None = Field(default=None, ge=0)
    turn_seq: int | None = Field(default=None, ge=0)
    session_ms: int | None = Field(default=None, ge=0)
    run_elapsed_ms: int | None = Field(default=None, ge=0)
    frame_age_ms: int | None = Field(default=None, ge=0)
    timebase: Timebase = 'unknown'
    screenshot_id: str | None = None
    observation_id: str | None = None
    image_size: tuple[int, int] | None = None

    @model_validator(mode='after')
    def _validate_source_semantics(self) -> EvidenceSource:
        if self.is_final:
            if self.kind != 'final_observation' or self.role != 'final_post_release':
                raise ValueError('Only a post-release final_observation may be marked is_final=True.')
            if self.capture_stage != 'post_release_refresh':
                raise ValueError('is_final=True requires explicit capture_stage="post_release_refresh".')
            if self.timebase not in ('run_elapsed_ms', 'session_ms'):
                raise ValueError('is_final=True requires an explicit timebase ("run_elapsed_ms" or "session_ms").')
        elif self.role == 'final_post_release':
            raise ValueError('role="final_post_release" requires is_final=True.')
        if self.kind == 'episode_frame':
            if self.is_final or self.role != 'historical_context':
                raise ValueError('In-play episode_frame samples are always historical_context with is_final=False.')
            if self.capture_stage not in (None, 'episode_sample'):
                raise ValueError('episode_frame capture_stage must be "episode_sample" or None.')
            if self.timebase != 'session_ms' or self.frame_seq is None:
                raise ValueError('episode_frame requires timebase="session_ms" and frame_seq.')
        if self.timebase == 'session_ms' and self.run_elapsed_ms is not None:
            raise ValueError('session_ms timebase must not carry run_elapsed_ms.')
        if self.timebase == 'run_elapsed_ms' and self.session_ms is not None:
            raise ValueError('run_elapsed_ms timebase must not carry session_ms.')
        if self.image_size is not None and (self.image_size[0] <= 0 or self.image_size[1] <= 0):
            raise ValueError('image_size dimensions must be positive.')
        return self


class GoalAssessment(Contract):
    """Structured read-only judgment returned by the independent visual verifier."""

    verdict: GoalVerdict = Field(
        description=(
            'satisfied ONLY when the unique post-release final visible image directly and unambiguously '
            'proves the entire original goal is met; not_met when visible evidence shows the goal is unmet '
            'or contradicted; unknown when evidence is ambiguous, occluded, or insufficient.'
        ),
    )
    visible_facts: list[str] = Field(
        min_length=1,
        max_length=6,
        description='Concrete, directly observable facts from the supplied image(s) only.',
    )
    goal_alignment: str = Field(
        min_length=1,
        max_length=280,
        description='Direct correspondence between the original goal requirements and visible_facts.',
    )
    missing_or_contradicting: str = Field(
        max_length=280,
        description=(
            'Concrete unmet requirement, contradicting visible fact, or uncertainty reason when '
            'verdict is not_met/unknown; empty string ONLY when verdict is satisfied.'
        ),
    )
    cited_sources: list[str] = Field(
        min_length=1,
        max_length=6,
        description='Exact source_id values from supplied evidence_sources supporting visible_facts.',
    )

    @model_validator(mode='after')
    def _validate_semantics(self) -> GoalAssessment:
        if any(not fact.strip() for fact in self.visible_facts):
            raise ValueError('Every visible_facts entry must be non-empty.')
        if not self.goal_alignment.strip():
            raise ValueError('goal_alignment must be non-empty.')
        if any(not src.strip() for src in self.cited_sources):
            raise ValueError('Every cited_sources entry must be non-empty.')
        if len(set(self.cited_sources)) != len(self.cited_sources):
            raise ValueError('cited_sources must not contain duplicates.')
        if self.verdict == 'satisfied' and self.missing_or_contradicting.strip():
            raise ValueError('A satisfied verdict must leave missing_or_contradicting empty.')
        if self.verdict != 'satisfied' and not self.missing_or_contradicting.strip():
            raise ValueError('not_met and unknown verdicts must explain what is missing, contradicting, or uncertain.')
        return self

    def check(self, allowed_sources: set[str], final_source_id: str) -> None:
        invalid_indices = [idx for idx, src in enumerate(self.cited_sources) if src not in allowed_sources]
        missing_final = self.verdict == 'satisfied' and final_source_id not in self.cited_sources
        if invalid_indices or missing_final:
            raise ValueError(
                build_cited_sources_grounding_message(
                    invalid_indices=invalid_indices,
                    allowed_sources=allowed_sources,
                    final_source_id=final_source_id,
                    missing_final_for_satisfied=missing_final,
                )
            )


class GoalVerificationRecord(Contract):
    """Auditable acceptance receipt separating Actor self-report from independent verification."""

    status: GoalVerificationStatus
    verified: bool
    verdict: Literal['satisfied', 'not_met', 'unknown', 'unverified']
    actor_reported_done: bool
    actor_claim: str = Field(default='', max_length=240)
    visible_facts: list[str] = Field(default_factory=list, max_length=6)
    goal_alignment: str = Field(default='', max_length=280)
    missing_or_contradicting: str = Field(default='', max_length=280)
    cited_sources: list[str] = Field(default_factory=list, max_length=6)
    available_sources: list[EvidenceSource] = Field(default_factory=list, max_length=6)
    controls_released: bool = True
    elapsed_ms: int | None = Field(default=None, ge=0)
    error: str | None = Field(default=None, max_length=240)
    verifier: dict[str, str] | None = None

    @model_validator(mode='after')
    def _enforce_invariants(self) -> GoalVerificationRecord:
        allowed = {src.source_id for src in self.available_sources}
        finals = [src for src in self.available_sources if src.is_final]
        if len(finals) > 1:
            raise ValueError('At most one post-release final evidence source may be marked is_final=True.')
        if any(not fact.strip() for fact in self.visible_facts):
            raise ValueError('Every visible_facts entry must be non-empty.')
        if len(set(self.cited_sources)) != len(self.cited_sources):
            raise ValueError('cited_sources must not contain duplicates.')
        if self.cited_sources and not set(self.cited_sources).issubset(allowed):
            raise ValueError('cited_sources must reference source_ids present in available_sources.')
        if self.verified:
            if self.status != 'verified' or self.verdict != 'satisfied':
                raise ValueError('verified=True requires status="verified" and verdict="satisfied".')
            if not self.controls_released:
                raise ValueError('Goal verification requires released controls.')
            if not self.visible_facts or not self.goal_alignment.strip():
                raise ValueError('verified=True requires visible_facts and goal_alignment.')
            if self.missing_or_contradicting.strip():
                raise ValueError('verified=True cannot contain missing_or_contradicting details.')
            if len(finals) != 1 or finals[0].image_size is None:
                raise ValueError('verified=True requires a unique decoded post-release final_observation source.')
            if not self.cited_sources or finals[0].source_id not in self.cited_sources:
                raise ValueError('verified=True requires citing the unique final_observation source.')
        else:
            if self.status == 'verified':
                raise ValueError('status="verified" requires verified=True.')
            if self.status == 'rejected':
                if self.verdict != 'not_met':
                    raise ValueError('status="rejected" requires verdict="not_met".')
                if not self.visible_facts or not self.goal_alignment.strip() or not self.missing_or_contradicting.strip():
                    raise ValueError('status="rejected" requires visible_facts, goal_alignment, and missing_or_contradicting.')
                if not self.cited_sources:
                    raise ValueError('status="rejected" requires cited_sources grounded in available_sources.')
            elif self.status == 'unknown':
                if self.verdict != 'unknown':
                    raise ValueError('status="unknown" requires verdict="unknown".')
                if not self.visible_facts or not self.goal_alignment.strip() or not self.missing_or_contradicting.strip():
                    raise ValueError('status="unknown" requires visible_facts, goal_alignment, and missing_or_contradicting.')
                if not self.cited_sources:
                    raise ValueError('status="unknown" requires cited_sources grounded in available_sources.')
            elif self.verdict != 'unverified':
                raise ValueError(f'status={self.status!r} requires verdict="unverified".')
        return self


@dataclass(frozen=True)
class GoalEvidenceBundle:
    """Bounded chronological images and source descriptors extracted after controls stop."""

    sources: tuple[EvidenceSource, ...]
    images: tuple[tuple[str, str, str], ...]
    evidence_error: str | None = None
    missing_reason: str | None = None
    context_warnings: tuple[str, ...] = ()

    @property
    def final_source_id(self) -> str | None:
        finals = [src.source_id for src in self.sources if src.is_final]
        return finals[0] if len(finals) == 1 else None

    @property
    def has_final_image(self) -> bool:
        return self.evidence_error is None and bool(self.images) and self.final_source_id is not None


def make_unverified_record(
    *,
    status: Literal['missing_evidence', 'verification_failed', 'verification_expired', 'verification_cancelled', 'skipped'],
    actor_claim: str,
    missing_or_contradicting: str,
    available_sources: tuple[EvidenceSource, ...] = (),
    error: str | None = None,
    elapsed_ms: int | None = None,
    verifier: dict[str, str] | None = None,
) -> GoalVerificationRecord:
    return GoalVerificationRecord(
        status=status,
        verified=False,
        verdict='unverified',
        actor_reported_done=True,
        actor_claim=str(actor_claim or '').strip()[:240],
        missing_or_contradicting=missing_or_contradicting[:280],
        available_sources=list(available_sources),
        controls_released=True,
        elapsed_ms=elapsed_ms,
        error=error[:240] if error else None,
        verifier=dict(verifier) if verifier else None,
    )


def goal_stop_reason(record: GoalVerificationRecord | dict[str, Any]) -> str:
    status = record.status if isinstance(record, GoalVerificationRecord) else str(record.get('status') or '')
    return {
        'verified': 'goal_verified',
        'rejected': 'goal_not_met',
        'unknown': 'goal_unknown',
        'missing_evidence': 'goal_missing_evidence',
        'verification_failed': 'goal_verification_failed',
        'verification_expired': 'goal_verification_expired',
        'verification_cancelled': 'goal_verification_cancelled',
        'skipped': 'goal_unverified',
    }.get(status, 'goal_unverified')


def row_status_for_verification(record: GoalVerificationRecord, stop: str | None) -> str:
    if record.verified:
        return 'verified'
    if stop in _USER_INTERRUPT_REASONS:
        return 'interrupted_by_user'
    if stop in ('cancelled', 'steered', 'goal_verification_cancelled') or record.status == 'verification_cancelled':
        return 'stopped'
    return 'unverified'


def outcome_summary(record: GoalVerificationRecord, stop: str | None) -> str:
    if record.verified:
        cited = ', '.join(record.cited_sources)
        return f'Goal independently verified ({cited}): {record.goal_alignment}'
    detail = record.missing_or_contradicting or record.error or (stop or record.status)
    return (
        f'Actor reported done, but independent visual verification did not confirm completion '
        f'({record.status}): {detail} Controls released; no further input dispatched.'
    )
