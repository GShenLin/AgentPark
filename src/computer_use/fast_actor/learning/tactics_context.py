"""Pure context assembly for short-horizon TacticalActor timing choices."""
from __future__ import annotations

from typing import Any


def build_tactical_context(
    *,
    goal: str,
    bindings: dict[int, Any],
    allowed: Any,
    note: Any,
    episode: Any,
    sample: Any,
    event: dict[str, Any],
    new_impacts: tuple[Any, ...] | list[Any],
    notices: tuple[dict[str, Any], ...],
) -> dict[str, Any]:
    """Assemble the serialized JSON context sent to choose_timing_trial."""
    retrieval = getattr(episode, 'retrieval', None)
    focused = set(getattr(retrieval, 'pinned', ())) | set(getattr(episode.clock, 'cooldown', ()))
    ranked_moves = sorted(
        episode.clock.moves.values(),
        key=lambda m: (
            m.number in focused,
            bool(getattr(m, 'validated', False)),
            bool(m.trials),
            -getattr(m, 'rejected', 0),
            getattr(m, 'last_observed', 0),
            m.number,
        ),
        reverse=True,
    )[:16]
    context: dict[str, Any] = dict(
        goal=goal,
        labels=bindings,
        advice=note.text if note else None,
        columns=['context', 'control', 'gesture', 'meaning', 'basis', 'requires'],
        moves=[
            dict(
                id=m.number,
                name=m.name,
                val=m.validated,
                rej=m.rejected,
                trials=[[t.actual_ms, t.hold_ms, t.result] for t in m.trials[-2:]],
                leads=[p.lead_ms for p in m.prefixes[:3]],
            )
            for m in ranked_moves
        ],
        recent=[dict(e, presses=dict(e['presses'])) for e in tuple(episode.short.history)[-2:]],
        observation_age_ms=event['observation_age_ms'],
    )
    if new_impacts:
        event['impact_frames'] = [s.frame for s in new_impacts]
        context['new_impact_tests'] = [s.timing.describe() for s in new_impacts[-3:] if s.timing]
    if getattr(episode, 'tutor', None):
        context['hypotheses'] = [
            [r.number, r.verified, r.hypothesis[:80]]
            for r in episode.tutor.curriculum.rules[:6]
        ]
    if notices:
        event['visual_events'] = [row['number'] for row in notices]
        context['visual_events'] = notices
    if sample.resources:
        context['resources'] = [
            dict(region=r.region, level=r.level, state=r.state, unavailable=r.unavailable)
            for r in sample.resources
        ]
    prompts = getattr(episode, 'prompts', None)
    if prompts and getattr(prompts, 'unwatched', None):
        seen = {k: v for k, v in prompts.unwatched.items() if k in allowed}
        if seen:
            context['observed_unwatched_keycaps'] = seen
    return context
