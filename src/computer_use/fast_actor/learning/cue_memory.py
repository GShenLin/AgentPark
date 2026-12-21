"""Store visible onsets with dispatch evidence. Recognition alone never grants an input."""
from __future__ import annotations

from pydantic import Field, model_validator

from ...realtime.color_cues import ColorCue
from ...realtime.drive_contracts import Drive
from ...realtime.policy import Contract
from ...contracts import ComputerUseError


class EntryExample(Contract):
    width: int = Field(gt=0)
    height: int = Field(gt=0)
    source: str = Field(min_length=1, max_length=128)
    drive: Drive

    @model_validator(mode='after')
    def triggered_policy(self):
        if self.drive.on_gauge is None:
            raise ValueError('Entry memory requires a visible gauge trigger.')
        return self


def entry_choices(examples, scope, records):
    """Existing same-session choices first. Show one recent example per layout, at most three slots."""
    choices = list(records)
    layouts = {len(d.on_gauge.regions) for d in choices}
    for item in examples:
        if len(choices) >= 3:
            break
        if (item.width, item.height) != (scope.area.width, scope.area.height):
            continue
        layout = len(item.drive.on_gauge.regions)
        if layout in layouts:
            continue
        try:
            item.drive.authorize(scope)
        except ComputerUseError:
            # A different task may grant only a subset of the original controls.
            continue
        choices.append(item.drive)
        layouts.add(layout)
    return tuple(choices)


class CueExample(Contract):
    width: int = Field(gt=0)
    height: int = Field(gt=0)
    cue: ColorCue
    source: str = Field(min_length=1, max_length=128)
    frames: list[int] = Field(min_length=1, max_length=64)

    @model_validator(mode='after')
    def check(self):
        self.cue.region.check(self.width, self.height)
        if self.cue.requires:
            self.cue.requires.region.check(self.width, self.height)
        if min(self.frames) < 0 or self.frames != sorted(set(self.frames)):
            raise ValueError('Expected ordered distinct source frames.')
        return self

    def available(self, size, controls):
        required = self.cue.response().controls_used()
        if self.cue.depletion:
            required.update(self.cue.depletion.avoid)
        if self.cue.position_switch:
            required.add(self.cue.position_switch.control)
        if self.cue.after_hold:
            required.add(self.cue.after_hold.control)
        return size == (self.width, self.height) and required.issubset(controls)

    def for_drive(self):
        # An explicit arm_now selects the current drive as the observation window.
        # The old encounter's gauge is not present. Keep every other condition.
        return ColorCue.model_validate({**self.cue.model_dump(), 'during_gauge': False})


def standby_cues_from_examples(examples, size, controls, *, limit: int = 4) -> tuple[ColorCue, ...]:
    """Select the newest distinct Actor-proven combat cues for 0ms combat-entry standby."""
    ordered = sorted(
        (item for item in examples if item.available(size, controls)),
        key=lambda item: 0 if item.cue.rise is not None else 1,
    )
    selected: list[ColorCue] = []
    seen: set[tuple[str, int, str]] = set()
    for item in ordered:
        cue = item.cue
        if cue.below is not None:
            # Only auto-arm compact, critical-threshold recovery cues at 0ms standby;
            # high-threshold or multi-second retreat macros starve player offense and heal completion.
            if cue.below > 0.45 or cue.retry_below > 0 or cue.response().duration_ms > 900:
                continue
        edge_kind = 'rise' if cue.rise is not None else ('below' if cue.below is not None else 'fall')
        hue_bucket = -1 if cue.tolerance >= 90 else (int(cue.hue) % 360) // 30
        steps = cue.response().steps
        first_control = steps[0].control if steps else (cue.control or '')
        key = (edge_kind, hue_bucket, first_control)
        if key in seen:
            continue
        seen.add(key)
        standby_cue = item.for_drive()
        if standby_cue.rise is not None:
            min_cd = max(850, standby_cue.hold_ms)
            if standby_cue.cooldown_ms < min_cd:
                standby_cue = standby_cue.model_copy(update={'cooldown_ms': min_cd})
        selected.append(standby_cue)
        if len(selected) >= limit:
            break
    return tuple(selected)


def _is_unhealthy_cue(row: dict) -> bool:
    if row.get('noisy_spam'):
        return True
    frames = int(row.get('frames', 0))
    gated_req = int(row.get('gated_requires', 0))
    active_frames = max(0, frames - int(row.get('gated_gauge', 0)))
    return active_frames >= 60 and gated_req > 0.5 * active_frames


def _matches_diag(cue: ColorCue, row: dict) -> bool:
    reg = row.get('region')
    if cue.pattern != row.get('pattern') or cue.control != row.get('control'):
        return False
    hue = row.get('hue')
    if hue is None:
        return False
    hue_diff = abs(cue.hue - int(hue))
    if min(hue_diff, 360 - hue_diff) > 15:
        return False
    if not reg or len(reg) != 4:
        return False
    rx, ry, rw, rh = int(reg[0]), int(reg[1]), int(reg[2]), int(reg[3])
    return not (
        cue.region.x + cue.region.width <= rx or rx + rw <= cue.region.x
        or cue.region.y + cue.region.height <= ry or ry + rh <= cue.region.y
    )


def remember_cues(examples, published, events, size, source, *, diagnostics=()):
    """Only accept an exact live policy/index with a real, uncontested new press.

    Automatically refuses to archive cues diagnosed as noisy_spam (either in final
    policy diagnostics or in any spam_damped event across the round) or broken-requires,
    and evicts previously archived duplicates proven unhealthy in live play.
    """
    unhealthy = [row for row in (diagnostics or ()) if _is_unhealthy_cue(row)]
    for event in events:
        if event.get('spam_damped'):
            unhealthy.append(dict(
                hue=event.get('hue'),
                pattern=event.get('pattern'),
                control=event.get('control'),
                region=list(event.get('region') or ()),
                noisy_spam=True,
            ))
    if unhealthy:
        examples[:] = [
            ex for ex in examples
            if not any(_matches_diag(ex.cue, row) for row in unhealthy)
        ]
    grouped = {}
    for event in events:
        if not event.get('triggered') or not event.get('presses') or event.get('yielded'):
            continue
        policy = event['policy']
        if policy not in published:
            continue
        cue = published[policy][event['cue_index']]
        if event['hue'] != cue.hue or event['pattern'] != cue.pattern:
            raise ValueError('Cue event does not match the published detector.')
        if unhealthy and any(_matches_diag(cue, row) for row in unhealthy):
            continue
        grouped.setdefault((policy, event['cue_index']), []).append(event['frame'])
    for (policy, index), frames in grouped.items():
        sample = CueExample(width=size[0], height=size[1], cue=published[policy][index],
                            frames=sorted(set(frames))[-64:], source=source)
        found = next((i for i, item in enumerate(examples) if
                      (item.width, item.height) == size and item.for_drive() == sample.for_drive()), None)
        if found is not None:
            prior = examples[found]
            if prior.source == sample.source:
                examples[found] = prior.model_copy(update={'frames': sorted(set(prior.frames + sample.frames))[-64:]})
            continue
        examples.insert(0, sample)
    del examples[16:]
