"""Structured dual-verdict review and bounded rework circuit-breaker contracts for collaboration groups."""
from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

if TYPE_CHECKING:
    from .contracts import GroupTaskDispatch
    from .repository import GroupRepository

ReviewSeverity = Literal["critical", "important", "minor"]
ReviewCategory = Literal["spec", "quality"]

DEFAULT_MAX_REWORK_ROUNDS = 3
HARD_MAX_REWORK_ROUNDS = 10

_ReviewText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=16000)]
_GitRef = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)]


class _ReviewContract(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class DiffRange(_ReviewContract):
    """Explicit base..head git reference range for artifact-by-path review handoff."""

    base_ref: _GitRef
    head_ref: _GitRef
    repo_path: str = Field(default="", max_length=2048)


class ReviewFinding(_ReviewContract):
    severity: ReviewSeverity
    category: ReviewCategory = "spec"
    summary: _ReviewText
    location: str = Field(default="", max_length=512)


class ReviewVerdict(_ReviewContract):
    """Single-pass dual-verdict review (Spec Compliance + Code Quality) with anti-silent-discard checks."""

    spec_compliant: bool
    quality_approved: bool
    findings: list[ReviewFinding] = Field(default_factory=list, max_length=100)
    unverifiable_items: list[str] = Field(default_factory=list, max_length=50)
    adjudication_note: str = Field(default="", max_length=8000)

    @model_validator(mode="after")
    def reject_approved_with_critical_findings(self):
        has_critical = any(item.severity == "critical" for item in self.findings)
        if has_critical and self.spec_compliant and self.quality_approved:
            raise ValueError(
                "review verdict cannot approve both spec_compliant and quality_approved while critical findings remain"
            )
        return self

    @property
    def approved(self) -> bool:
        return self.spec_compliant and self.quality_approved


def resolve_rework_bounds(
    repo: "GroupRepository",
    db,
    *,
    group_id: str,
    rework_of_task_id: str | None,
    requested_max_rework_rounds: int,
) -> tuple[int, int, str]:
    """Compute (rework_round, max_rework_rounds, parent_dispatch_id) with hard circuit breaker."""
    if not rework_of_task_id:
        return 0, requested_max_rework_rounds, ""
    from .contracts import GroupConflict, GroupNotFound
    from .repository import timestamp
    prior = repo.read_dispatch(db, rework_of_task_id)
    if prior.group_id != group_id:
        raise GroupNotFound("rework_of_task_id does not belong to this group")
    next_round = prior.rework_round + 1
    if next_round > prior.max_rework_rounds:
        prior.rework_exhausted = True
        prior.updated_at = timestamp()
        repo.save_dispatch(db, prior)
        raise GroupConflict(
            f"rework circuit breaker tripped ({prior.rework_round}/{prior.max_rework_rounds} rounds); "
            "record an explicit ReviewVerdict adjudication instead of dispatching another rework loop"
        )
    return next_round, prior.max_rework_rounds, prior.id


def record_dispatch_review_verdict(
    repo: "GroupRepository",
    group_id: str,
    leader_id: str,
    dispatch_id: str,
    verdict: ReviewVerdict,
) -> "GroupTaskDispatch":
    """Persist a leader's dual-verdict review or circuit-breaker adjudication onto a dispatch."""
    from .contracts import GroupConflict, GroupNotFound, GroupPermissionError
    from .repository import timestamp
    with repo.transaction() as db:
        group = repo.read(db, group_id, leader_id)
        if group.leader_id != leader_id:
            raise GroupPermissionError("only the group leader can record a review verdict")
        dispatch = repo.read_dispatch(db, dispatch_id)
        if dispatch.group_id != group.id:
            raise GroupNotFound("group task dispatch not found")
        if dispatch.rework_round >= dispatch.max_rework_rounds and not verdict.approved:
            if not verdict.adjudication_note.strip():
                raise GroupConflict(
                    "adjudication_note is required when closing an exhausted rework loop without approval"
                )
            dispatch.rework_exhausted = True
        now = timestamp()
        dispatch.review_verdict = verdict
        dispatch.updated_at = now
        repo.save_dispatch(db, dispatch)
        repo.event(
            db,
            group,
            "group_task_reviewed",
            leader_id,
            {
                "dispatch_id": dispatch.id,
                "approved": verdict.approved,
                "spec_compliant": verdict.spec_compliant,
                "quality_approved": verdict.quality_approved,
                "findings_count": len(verdict.findings),
                "rework_round": dispatch.rework_round,
            },
            recipients=[],
        )
        return dispatch


__all__ = [
    "DEFAULT_MAX_REWORK_ROUNDS",
    "DiffRange",
    "HARD_MAX_REWORK_ROUNDS",
    "ReviewCategory",
    "ReviewFinding",
    "ReviewSeverity",
    "ReviewVerdict",
    "record_dispatch_review_verdict",
    "resolve_rework_bounds",
]
