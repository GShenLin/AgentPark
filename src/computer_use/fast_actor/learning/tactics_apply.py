"""Pure validity and executable-action evaluation for TacticalActor.apply()."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from .tactics_diagnostics import apply_obsolete_reason, expiry_metadata


@dataclass(frozen=True)
class TacticalApplyPlan:
    """Validated, side-effect-free decision describing what TacticalActor.apply() must execute."""

    action: Literal['skip', 'reject', 'apply']
    status: str | None = None
    expiry: dict | None = None
    clear_watch: bool = False
    install_watch: bool = False
    apply_guard: bool = False
    revoke_guard: bool = False
    apply_recall: bool = False
    can_guard: bool = False


def evaluate_tactical_proposal(
    proposal,
    short,
    epoch,
    generation: int,
    *,
    retrieval=None,
    after: int = -1,
    terminal_cutoff: int = -1,
    segment: int | None = None,
    anchor_present: bool | None = None,
    elapsed_sec: float,
    max_age_sec: float,
) -> TacticalApplyPlan:
    """Resolve validity, arming blocks, and non-arming cleanup for one pending tactical Proposal."""
    if not proposal or generation != short.generation or not generation or short.appointment:
        return TacticalApplyPlan(action='skip')
    if proposal.event['frame'] < max(after, terminal_cutoff):
        return TacticalApplyPlan(
            action='reject',
            status='expired_encounter',
            expiry=expiry_metadata('apply', 'encounter_advanced'),
        )
    obsolete_reason = apply_obsolete_reason(
        proposal.epoch is not epoch or epoch.is_set(),
        elapsed_sec > max_age_sec,
        proposal.policy != generation and generation != proposal.policy + 1,
    )
    if obsolete_reason is not None:
        return TacticalApplyPlan(
            action='reject',
            status='obsolete',
            expiry=expiry_metadata('apply', obsolete_reason),
        )
    can_guard = bool(
        short.allow_experiment or (
            short.allow_refine and (proposal.policy == generation or not short.guard_explicit)
        )
    )
    if not short.allow_prompt and not can_guard and retrieval is None:
        return TacticalApplyPlan(action='skip')
    would_arm = bool((can_guard and proposal.plan is not None) or (short.allow_prompt and proposal.watch is not None))
    observation_interrupted = bool(
        would_arm
        and proposal.source_anchor_present
        and proposal.source_segment is not None
        and segment is not None
        and segment != proposal.source_segment
        and anchor_present is False
    )
    if observation_interrupted:
        # Reject expired arming and recall writes, while still executing non-arming
        # cleanup that this choice already decided: drop any prior watch that would
        # have been cleared or replaced, and apply an authorized empty-guard revoke
        # without touching a newer explicit guard or replacing with an expired plan.
        return TacticalApplyPlan(
            action='reject',
            status='expired_observation',
            expiry=expiry_metadata('apply', 'observation_interrupted'),
            clear_watch=True,
            revoke_guard=bool(can_guard and proposal.plan is None and short.guard is not None),
            can_guard=can_guard,
        )
    if proposal.plan and not proposal.plan.controls.issubset(short.controls):
        return TacticalApplyPlan(action='reject', status='out_of_scope')
    if proposal.plan and (
        any({a, b} == proposal.plan.primary_controls for a, b in short.directions.opposing)
        or (
            proposal.plan.fallback
            and any({a, b} == proposal.plan.fallback.controls for a, b in short.directions.opposing)
        )
    ):
        return TacticalApplyPlan(action='reject', status='conflicting_directions')
    install_watch = bool(proposal.watch and short.allow_prompt)
    return TacticalApplyPlan(
        action='apply',
        clear_watch=not install_watch,
        install_watch=install_watch,
        apply_guard=can_guard,
        apply_recall=retrieval is not None,
        can_guard=can_guard,
    )
