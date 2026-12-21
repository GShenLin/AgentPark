"""Precision-guard timing search and hold-duration compatibility."""
from __future__ import annotations


def compatible_hold(observed_ms: int, planned_ms: int) -> bool:
    """Group short/tap precision guards together and tolerate moderate hold-duration drift."""
    if observed_ms <= 240 and planned_ms <= 240:
        return True
    return abs(observed_ms - planned_ms) <= max(80, round(0.35 * planned_ms))


def choose_guard_lead(move, plan, *, available_ms: int = 2000, pending=()) -> int:
    """Explore lead intervals per move and control, tightening from normal guard toward perfect guard."""
    lo, hi = plan.latest_ms, min(plan.earliest_ms, available_ms)
    if hi <= lo:
        return lo
    grid = [round(lo + (hi - lo) * i / 4) for i in (2, 1, 3, 0, 4)]
    if hi - lo >= 80:
        grid.extend(round(lo + (hi - lo) * i / 8) for i in (3, 5, 1, 7))
    by_lead: dict[int, list[float]] = {lead: [] for lead in dict.fromkeys(grid)}
    compatible_trials = [
        t for t in move.trials
        if t.control == plan.control and t.companion == plan.companion
        and compatible_hold(t.hold_ms, plan.hold_ms) and lo <= t.actual_ms <= hi
    ]
    for trial in compatible_trials:
        key = min(by_lead, key=lambda x: abs(x - trial.actual_ms))
        by_lead[key].append({'perfect': 1.0, 'guard': 0.5, 'evade': 0.5, 'hit': 0.0}[trial.result])

    tested = set(pending) | {t.requested_ms for t in compatible_trials}
    has_positive = any(any(v > 0 for v in values) for values in by_lead.values())
    if not has_positive:
        for test in reversed(move.timing_experiments):
            if (test.response.control == plan.control and test.response.companion == plan.companion
                    and compatible_hold(test.response.hold_ms, plan.hold_ms)
                    and lo <= test.lead_ms <= hi and test.lead_ms not in tested):
                return test.lead_ms

    # If normal guard succeeded without a perfect guard yet, probe closer to contact
    # to walk into the narrower precision-defense window.
    has_perfect = any(t.result == 'perfect' for t in compatible_trials)
    tighter_probe = None
    if not has_perfect:
        guard_leads = [t.actual_ms for t in compatible_trials if t.result == 'guard']
        if guard_leads:
            candidate = max(lo, min(guard_leads) - 35)
            if candidate < min(guard_leads) and all(abs(candidate - seen) >= 15 for seen in tested):
                tighter_probe = candidate
                by_lead.setdefault(tighter_probe, [])

    def utility(key: int) -> float:
        results = by_lead[key]
        return (sum(results) + 0.5) / (len(results) + 1) + 0.5 / (len(results) + 1) ** 0.5

    errors = [r - move.correction_ms for r in move.residuals]
    uncertain = [
        e for e in move.exposures
        if e.control == plan.control and e.companion == plan.companion
        and compatible_hold(e.hold_ms, plan.hold_ms) and (not e.same_move or not e.complete)
    ][-4:]

    def merit(key: int) -> float:
        overlaps = sum(0 <= key + err <= plan.hold_ms for err in errors)
        within = sum(0 < key + e.actual_ms - e.requested_ms < plan.hold_ms for e in uncertain)
        seen_uncertain = sum(e.requested_ms == key for e in uncertain)
        probe_bonus = 0.08 if key == tighter_probe else 0.0
        return (
            utility(key)
            + probe_bonus
            + 0.2 * overlaps / (len(errors) + 1)
            - 0.3 * pending.count(key)
            + 0.1 * within / (len(uncertain) + 1)
            - 0.1 * seen_uncertain
        )

    return max(by_lead, key=merit)
