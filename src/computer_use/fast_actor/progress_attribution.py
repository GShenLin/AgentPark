"""Domain-general goal-progress attribution for visual effect verification.

Separates three orthogonal judgments across both live and desktop reviews:
1. Visible event (`effect`): what changed on screen.
2. Goal progress direction (`goal_progress`): whether the change advances a
   normal goal, satisfies an explicitly requested check/experiment, is a
   setback/reset/regression, is neutral/incidental, or is unclear.
3. Affected subject (`affected_subject`): what entity actually changed
   (`goal_target`, `route_or_stage`, `self_only`, `unrelated_or_view`, `unclear`).

No keyword matching, key names, bar colors, game-specific rules, or heuristic
scoring are used anywhere in this module.
"""
from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from typing import Literal


GoalProgress = Literal[
    'advances_goal',
    'matches_requested_check',
    'setback_or_reset',
    'neutral',
    'unclear',
]

AffectedSubject = Literal[
    'goal_target',
    'route_or_stage',
    'self_only',
    'unrelated_or_view',
    'unclear',
]

CreditDenialReason = Literal[
    'setback_or_reset',
    'non_advancing_goal_progress',
    'unclear_goal_progress',
    'unclear_affected_subject',
    'self_only_not_requested',
    'unrelated_or_view_subject',
    'non_route_crossing_subject',
]

CREDITABLE_EFFECTS = frozenset({'crossed', 'objective_changed', 'verified_action'})
ADVANCING_SUBJECTS = frozenset({'goal_target', 'route_or_stage'})
REQUESTED_CHECK_SUBJECTS = frozenset({'goal_target', 'route_or_stage', 'self_only'})
NON_PASSAGE_GOAL_PROGRESS = frozenset({'setback_or_reset', 'unclear'})


ATTRIBUTION_INSTRUCTIONS = (
    ' Separate the visible event (effect), its direction relative to the current goal (goal_progress), '
    'and what actually changed (affected_subject). '
    'Distinguish a normal progression goal from an explicit check/experiment goal. '
    'Set goal_progress to advances_goal only when the visible AFTER change positively advances or fulfills '
    'a normal progression goal (such as reaching a new required stage/milestone, crossing forward on the intended '
    'route, or a directly verified change on the intended external target/task object). '
    'Set goal_progress to matches_requested_check ONLY when the current stated goal explicitly asks to test, '
    'trigger, or verify a failure, defeat, self-damage, reset, maintenance state, or diagnostic experiment, '
    'and the AFTER frame directly confirms that requested outcome (report it with verified_action or '
    'objective_changed; do not label a non-route self check as crossed). '
    'When the current goal does NOT explicitly request observing that failure, self-damage, or reset, set '
    'goal_progress to setback_or_reset for defeat, failure, error/rejection, loss, reset, respawn, involuntary '
    'backtrack, or unintended self-damage/penalty, and leave milestone empty. '
    'Set goal_progress to neutral for incidental, cosmetic, defensive/maintenance, camera, or ordinary revisit '
    'changes that neither advance nor regress the current goal. '
    'Set goal_progress to unclear when the visible difference cannot determine whether the current goal advanced. '
    'Set affected_subject to goal_target only when the intended external target, opponent, obstacle, document, '
    'form, or task UI object itself visibly changed in the requested way. '
    'Set affected_subject to route_or_stage only when the spatial route location crossed a real boundary or the '
    'mission/workflow transitioned to a new stage (required for effect=crossed or player-guided relocation). '
    'Set affected_subject to self_only when only the controlled actor/character own condition, status, posture, '
    'resources, defeat, or local state changed without a verified external target or route change. '
    'Set affected_subject to unrelated_or_view when only camera view, cursor, transient motion, or unrelated UI changed. '
    'Set affected_subject to unclear whenever the affected entity cannot be unambiguously confirmed from visible '
    'evidence (for example an attack motion, sparks, splash, or transition without verified target state change). '
    'Never treat unintended failure, defeat, respawn, self-damage, or unattributed impact visuals as advances_goal '
    'or goal_target; still report the true visible change in evidence so history preserves what happened.'
)


@dataclass(frozen=True)
class ProgressAttribution:
    """Deterministic credit and route-passage eligibility derived strictly from structured review fields."""
    credit_eligible: bool
    passage_eligible: bool
    records_passage: bool
    is_setback: bool
    denial_reason: CreditDenialReason | None = None


def evaluate_progress_attribution(
    *,
    effect: str,
    goal_progress: GoalProgress,
    affected_subject: AffectedSubject,
) -> ProgressAttribution:
    """Evaluate whether a reviewed observation may earn progress credit or record route passage."""
    is_setback = goal_progress == 'setback_or_reset'
    passage_eligible = (
        effect in ('crossed', 'view_only')
        and affected_subject == 'route_or_stage'
        and goal_progress not in NON_PASSAGE_GOAL_PROGRESS
    )

    if effect not in CREDITABLE_EFFECTS:
        return ProgressAttribution(
            credit_eligible=False,
            passage_eligible=passage_eligible,
            records_passage=False,
            is_setback=is_setback,
            denial_reason=None,
        )

    if goal_progress == 'setback_or_reset':
        return ProgressAttribution(False, passage_eligible, False, True, 'setback_or_reset')
    if goal_progress == 'neutral':
        return ProgressAttribution(False, passage_eligible, False, False, 'non_advancing_goal_progress')
    if goal_progress == 'unclear':
        return ProgressAttribution(False, passage_eligible, False, False, 'unclear_goal_progress')

    if affected_subject == 'unclear':
        return ProgressAttribution(False, passage_eligible, False, False, 'unclear_affected_subject')
    if affected_subject == 'unrelated_or_view':
        return ProgressAttribution(False, passage_eligible, False, False, 'unrelated_or_view_subject')

    if effect == 'crossed':
        if affected_subject != 'route_or_stage':
            return ProgressAttribution(False, False, False, False, 'non_route_crossing_subject')
        return ProgressAttribution(True, passage_eligible, True, False, None)

    if goal_progress == 'advances_goal':
        if affected_subject in ADVANCING_SUBJECTS:
            records_passage = effect == 'objective_changed' and affected_subject == 'route_or_stage'
            return ProgressAttribution(True, passage_eligible, records_passage, False, None)
        return ProgressAttribution(False, passage_eligible, False, False, 'self_only_not_requested')

    if goal_progress == 'matches_requested_check':
        if affected_subject in REQUESTED_CHECK_SUBJECTS:
            records_passage = effect == 'objective_changed' and affected_subject == 'route_or_stage'
            return ProgressAttribution(True, passage_eligible, records_passage, False, None)
        return ProgressAttribution(False, passage_eligible, False, False, 'unrelated_or_view_subject')

    return ProgressAttribution(False, passage_eligible, False, False, 'unclear_goal_progress')


class RouteOriginMemory:
    """Track verified spatial/stage route origins per observed view without fabricating UI origins."""

    def __init__(self) -> None:
        self._route_nodes: set[int] = set()
        self._view_origins: dict[int, str] = {}

    def clear(self) -> None:
        self._route_nodes.clear()
        self._view_origins.clear()

    def origin_for(self, before_index: int) -> str | None:
        """Return the verified route origin for the exact BEFORE view, or None if unverified."""
        return self._view_origins.get(before_index)

    def record(
        self,
        *,
        view: int,
        place: str,
        to_node: int,
        goal_progress: GoalProgress,
        affected_subject: AffectedSubject,
        is_route_arrival: bool,
        prior_nodes: Collection[int],
    ) -> None:
        """Register a view's place as a verified route origin only when grounded by arrival or known route node."""
        if not place:
            return
        if is_route_arrival:
            self._route_nodes.add(to_node)
            self._view_origins[view] = place
            return
        if goal_progress == 'setback_or_reset' or affected_subject == 'self_only':
            return
        if to_node in self._route_nodes or to_node in prior_nodes:
            self._view_origins[view] = place
