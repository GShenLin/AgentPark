"""Game-agnostic audit of combat-opening skills and entry policies.

Detects skills/abilities pressed during the opening seconds of an encounter
that repeatedly precede stamina collapse or immediate unblocked damage, and
prevents losing openers from poisoning entry_examples[0] across attempts.
"""
from __future__ import annotations

from ..learning.recording import Clip


def audit_opening_skills(clip: Clip, movement_keys=(), *, exclude_controls=()) -> list[dict]:
    """Audit non-basic skills pressed in the first 6.5s of an encounter for early harm."""
    if not clip.inputs or not clip.samples:
        return []
    first_input_ms = min(e.ms for e in clip.inputs if e.down) if any(e.down for e in clip.inputs) else clip.samples[0].ms
    window_end = first_input_ms + 6500
    skip = {'move_relative', *movement_keys, *exclude_controls}
    seen: dict[str, list[int]] = {}
    for edge in clip.inputs:
        if not edge.down or edge.key in skip or edge.ms > window_end:
            continue
        seen.setdefault(edge.key, []).append(edge.ms)
    if not seen:
        return []

    findings: list[dict] = []
    for key, times in seen.items():
        first_ms = times[0]
        losses_after = [
            loss for loss in clip.discrete_losses
            if first_ms <= loss.at_ms <= first_ms + 2800
        ]
        before_bars = _bar_levels_near(clip.samples, first_ms - 500, first_ms + 40)
        after_bars = _bar_levels_min(clip.samples, first_ms + 120, first_ms + 2000)
        bar_drops = {}
        stamina_collapse = False
        for idx, b_val in before_bars.items():
            a_val = after_bars.get(idx)
            if a_val is None:
                continue
            delta = round(a_val - b_val, 3)
            if delta <= -0.18:
                bar_drops[idx] = delta
            if a_val <= 0.12 and b_val >= 0.25:
                stamina_collapse = True
        if not losses_after and not stamina_collapse and not bar_drops:
            continue
        row = dict(
            control=key,
            first_press_offset_ms=first_ms - first_input_ms,
            presses_in_opener=len(times),
            losses_within_2800ms=len(losses_after),
        )
        if losses_after:
            row['first_loss_delay_ms'] = losses_after[0].at_ms - first_ms
            row['hp_drop'] = round(losses_after[0].before - losses_after[0].after, 3)
        if bar_drops:
            row['bar_drops'] = bar_drops
        if stamina_collapse:
            row['resource_collapse'] = True
        findings.append(row)
    findings.sort(key=lambda r: (bool(r.get('resource_collapse')), r['losses_within_2800ms']), reverse=True)
    return findings


def _bar_levels_near(samples, start_ms: int, end_ms: int) -> dict[int, float]:
    out: dict[int, float] = {}
    for s in samples:
        if start_ms <= s.ms <= end_ms and s.resources:
            for r in s.resources:
                if r.level is not None:
                    out[r.index] = r.level
    return out


def _bar_levels_min(samples, start_ms: int, end_ms: int) -> dict[int, float]:
    out: dict[int, float] = {}
    for s in samples:
        if start_ms <= s.ms <= end_ms and s.resources:
            for r in s.resources:
                if r.level is not None:
                    prev = out.get(r.index)
                    out[r.index] = r.level if prev is None else min(prev, r.level)
    return out


def entry_opener_controls(drive, movement_keys=(), *, exclude_controls=()) -> set[str]:
    """Return non-movement controls scheduled in the opening 3s of an on_gauge entry policy."""
    og = getattr(drive, 'on_gauge', None)
    if og is None or getattr(og, 'action', None) is None:
        return set()
    skip = {'move_relative', *movement_keys, *exclude_controls}
    used = set()
    for step in og.action.steps:
        if step.at_ms <= 3000 and step.control not in skip:
            used.add(step.control)
    return used


def demote_harmful_entries(entries: list, findings: list[dict], *, outcome: str | None) -> list[str]:
    """Drop or demote entry_examples whose opener casts skills linked to early collapse/damage."""
    if not entries or not findings:
        return []
    harmful = {
        row['control'] for row in findings
        if row.get('resource_collapse')
        or any(delta <= -0.35 for delta in row.get('bar_drops', {}).values())
        or (outcome == 'defeat' and row.get('losses_within_2800ms', 0) >= 1)
    }
    if not harmful:
        return []
    clean = [e for e in entries if not (entry_opener_controls(e.drive) & harmful)]
    bad = [e for e in entries if entry_opener_controls(e.drive) & harmful]
    if bad:
        entries[:] = clean
        return sorted(harmful)
    return []
