"""Actor policy choices and control-scoped wire schema for continuous play."""
from __future__ import annotations

from typing import Literal

from pydantic import Field, model_validator

from ..contracts import ComputerUseError
from ..realtime.action_space import ActionChunk, ChunkAction, LiveKey
from ..realtime.drive import Drive
from ..realtime.icon_watch import IconSample, IconWatch
from ..realtime.interception import Intercept
from ..realtime.move_clock import GuardPlan
from ..realtime.move_playbook import CounterProposal
from ..realtime.policy import Box
from ..realtime.combat_observation import explicit_combat_intent
from ..realtime.policy import Contract
from ..realtime.short_horizon import Trial
from .live_memory import Recall
from .live_schema import _TOP_LEVEL_SIBLING_ORDER, live_tool
from .spatial import MapObservation


class LiveDecisionError(ComputerUseError):
    """A policy references state that is absent from the current review."""


class Decision(Contract):
    kind: Literal['drive', 'maintain', 'recall', 'done', 'debrief', 'blocked', 'needs_confirmation']
    summary: str = Field(min_length=1, max_length=240)
    menu_control: LiveKey | None = Field(default=None, description=(
        'For a visible in-game menu use kind=drive with menu_control INSTEAD of drive. '
        'One confirmed key tap, then observe. Never combine a menu exit with travel.'))
    drive: Drive | None = Field(default=None, description=(
        'Drive controls ONLY (view/keys/drive-local fields). '
        'NEVER nest top-level decision options inside drive — place them at TOP LEVEL alongside kind and drive.'))
    recall: Recall | None = Field(default=None, description=(
        'Top-level (sibling of drive): recorded policy selection for kind=recall.'))
    lesson: int | None = Field(default=None, ge=1, description='ID of the prior plan you apply here.')
    study_controls: bool = Field(default=False, description=(
        'Save THIS visible instruction page for full label recognition after release, even when leaving now.'))
    used_advice: bool = Field(default=False, description='Your choice actually uses the newly delivered optional note.')
    checkpoint: Literal['active', 'observed', 'contradicted', 'unsafe'] | None = Field(
        default=None, description='Director subtask status on the current frame. Explain evidence in summary. '
        'Use active for intermediate steps. This cannot establish overall completion.')
    independent_chunk: bool = Field(default=False, description=(
        'A chunk issued while measuring a target inherits its confirmed loss condition. Set true only '
        'for independent actions that should continue unchanged after this target disappears.'))
    trial: Trial | None = Field(default=None, description=(
        'Top-level (sibling of drive): short-horizon rule timing trial for this drive (or recall when available).'))
    defer_prompt: bool = Field(default=False, description='Disable short-Actor keycap responses for this drive.')
    defer_guard: bool = Field(default=False, description=(
        'Top-level (sibling of drive): disable short-horizon guard experiments for this policy. '
        'Mutually exclusive with guard.'))
    guard: GuardPlan | None = Field(default=None, description=(
        'Top-level (sibling of drive): default timing experiment for recognized attacks without a dedicated '
        'per-move counter. Choose control, hold and acceptable lead range. Local experiments optimize within your bounds.'))
    move_counters: list[CounterProposal] = Field(default_factory=list, max_length=4, description=(
        'Top-level (sibling of drive): author or update dedicated per-move single- or multi-beat counters '
        '(e.g. beat 0 at_ms=0 block, beat 1 at_ms=340 dodge) bound to specific move_id values in the move catalog.'))
    adopt_counters: list[int] = Field(default_factory=list, max_length=8, description=(
        'Top-level (sibling of drive): authorize proposed per-move counters by move_id from counter_proposals '
        'so they execute immediately.'))
    intercept: Intercept | None = Field(default=None, description=(
        'Top-level (sibling of drive): local response to moving tracks projected to enter your chosen zone '
        'on fresh frames. Optional after_clear only after a completed response and two clear samples. This drive only.'))
    reuse_intercept: bool = Field(default=False, description=(
        'Top-level (sibling of drive): re-arm the displayed intercept plan on new evidence only. Omit intercept.'))
    on_loss: ActionChunk | None = Field(default=None, description=(
        'Top-level (sibling of drive): one finite response (repeat MUST be false) on the next confirmed player '
        'meter drop. ONLY valid with kind=drive (or recall when available) — omit completely on other kinds. '
        'This reacts after a measured loss, it does not predict the first hit.'))
    if_obstructed: ActionChunk | None = Field(default=None, description=(
        'Top-level (sibling of drive): alternative finite chunk you choose for this drive ONLY if the concurrent '
        'verifier confirms obstruction or local repeated obstruction matches this same unsteered '
        'approach and a directional detour. Replaces drive.chunk. No waiting.'))
    remember_icons: list[IconSample] = Field(default_factory=list, max_length=8, description=(
        'Save distinct visible symbols from this review by new name for icon_watch. Local to this viewport.'))
    take_over: bool = Field(default=False, description=(
        'End the observed active_reaction now and apply this drive or recall. '
        'Keep the rule for future events. Does not withdraw a newer response.'))
    keep_trigger: bool = Field(default=False, description=(
        'Top-level (sibling of drive): with a new drive, preserve the currently armed_entry trigger, its response '
        'and cues. Only before onset. Do not include a new trigger or cues.'))
    reuse_icons: bool = Field(default=False, description=(
        'Repeat only the previous icon_watch with this new drive. Omit drive.icon_watch.'))
    reuse_cues: bool = Field(default=False, description=(
        'Top-level (sibling of drive): use available_cues from the earlier run with this drive. '
        'Add reserve_cues=true to keep them.'))
    arm_now: list[int] = Field(default_factory=list, max_length=8, description=(
        'Top-level (sibling of drive): unique IDs for drive (or recall when available). Excludes keep_trigger and '
        'reuse_cues. Arm now without the historical gauge gate, retaining visual conditions and responses. '
        'Set reserve_cues to retain across drives.'))
    reserve_cues: bool = Field(default=False, description=(
        'Top-level (sibling of drive): keep these cues across drives. Save [] to clear. '
        'Otherwise a drive without its own cues inherits the saved reactions.'))
    map_view: MapObservation | None = Field(default=None, description=(
        'On the current flat map only, record your position before acting. Reuse the same surface name.'))
    alternate_exits: list[Box] = Field(default_factory=list, max_length=4, description=(
        'Top-level: at an unfamiliar fork, offer other equally safe, reachable exits in preference order. '
        'Current viewport boxes, disjoint from drive.target and each other. Plain forward track travel only. '
        'Local exploration may select one of these instead of a previously unsuccessful target.'))

    @model_validator(mode='after')
    def check(self):
        if self.menu_control is not None:
            allowed = {'kind', 'summary', 'menu_control', 'used_advice', 'lesson', 'study_controls', 'checkpoint',
                       'map_view'}
            if self.kind != 'drive' or set(self.model_dump(exclude_defaults=True)) - allowed:
                raise ValueError('Use kind=drive with menu_control alone. Omit drive and all other action fields.')
            return self
        if self.independent_chunk and self.kind not in ('drive', 'recall'):
            raise ValueError('An independent chunk requires a drive or recall.')
        if self.defer_guard and (self.guard or self.kind not in ('drive', 'recall')):
            raise ValueError('Defer only on a replacement policy without an explicit guard.')
        if self.arm_now and (self.kind not in ('drive', 'recall') or self.reuse_cues or self.keep_trigger
                             or len(set(self.arm_now)) != len(self.arm_now)):
            raise ValueError('Choose distinct IDs on drive or recall. Omit reuse_cues and keep_trigger with arm_now.')
        if self.intercept and self.reuse_intercept:
            raise ValueError('Choose a new intercept or reuse the displayed one.')
        if (self.intercept or self.reuse_intercept) and self.kind not in ('drive', 'recall'):
            raise ValueError('Intercept requires a new drive or recall.')
        if self.on_loss and (self.kind not in ('drive', 'recall') or self.on_loss.repeat):
            raise ValueError('on_loss requires a drive and a finite response.')
        if (self.trial or self.guard or self.move_counters or self.adopt_counters) and self.kind not in ('drive', 'recall'):
            raise ValueError('A trial requires an actor policy.')
        if self.if_obstructed and (self.kind != 'drive' or self.if_obstructed.repeat):
            raise ValueError('Use a finite alternative with a drive.')
        arming = self.kind == 'recall' and self.recall is not None and self.recall.phase == 'arm'
        if (self.kind == 'drive' or arming) != (self.drive is not None):
            raise ValueError('Provide a drive exactly for kind=drive or kind=recall with phase=arm.')
        if self.keep_trigger and (self.kind != 'drive' or self.reuse_cues or self.drive.cues
                                  or self.drive.on_gauge or self.drive.on_no_depletion):
            raise ValueError('keep_trigger requires a new drive without a separate trigger or cues.')
        if arming and (self.reuse_cues or self.drive.cues or self.drive.on_gauge or self.drive.on_no_depletion):
            raise ValueError('arm takes the recorded trigger and cues. Use recall.add_cues to adapt.')
        if (self.kind == 'recall') != (self.recall is not None):
            raise ValueError('Only recall requires a recorded policy selection.')
        if self.take_over and self.kind not in ('drive', 'recall'):
            raise ValueError('A reaction takeover requires a replacement drive or recall.')
        if self.reserve_cues and self.kind not in ('drive', 'recall'):
            raise ValueError('Reserve reactions only when publishing a policy.')
        if self.reuse_icons and (self.drive is None or self.drive.icon_watch is not None):
            raise ValueError('Reuse icon bindings with a drive without its own icon_watch.')
        if self.reuse_cues and (self.drive is None or self.drive.cues):
            raise ValueError('Reuse saved cues with a drive without its own cues.')
        if self.alternate_exits:
            d = self.drive
            if (self.kind != 'drive' or not d or not d.travel or d.view != 'track' or not d.target
                    or len(d.keys) != 1 or self.map_view or self.if_obstructed or self.take_over
                    or d.chunk or d.watch or d.icon_watch or d.on_stillness or self.reuse_icons
                    or explicit_combat_intent(d, decision=self)):
                raise ValueError('alternate_exits requires plain single-key forward track travel.')
            boxes = [d.target, *self.alternate_exits]
            for i, a in enumerate(boxes):
                for b in boxes[:i]:
                    if (min(a.x+a.width, b.x+b.width) > max(a.x, b.x)
                            and min(a.y+a.height, b.y+b.height) > max(a.y, b.y)):
                        raise ValueError('Provide disjoint boxes for different exits.')
        return self

    def resolve(self, records, available, reserved, *, armed=None, prior_watch: IconWatch | None = None):
        if self.menu_control is not None:
            return Drive(view='pan', keys=[], chunk_wait_ms=0, chunk_requires_unchanged=True,
                         chunk=ActionChunk(steps=[ChunkAction(control=self.menu_control)]))
        base = self.drive
        if self.reuse_icons:
            if prior_watch is None:
                raise LiveDecisionError('No previous icon_watch in this scene. Supply an explicit binding.')
            base = Drive.model_validate({**base.model_dump(), 'icon_watch': prior_watch})
        if self.keep_trigger:
            if not armed or not armed.on_gauge:
                raise LiveDecisionError('No current entry trigger. Omit keep_trigger or inspect the new scene before re-arming.')
            return Drive.model_validate({**base.model_dump(), 'on_gauge': armed.on_gauge,
                                         'on_no_depletion': armed.on_no_depletion, 'cues': armed.cues})
        drive = self.recall.resolve(records, base) if self.recall else base
        if self.reuse_cues:
            if not available:
                raise LiveDecisionError('No matching saved reactions for this scene. Omit reuse_cues.')
            return drive.model_copy(update=dict(cues=available))
        if drive and reserved and not self.reserve_cues and not drive.cues:
            return drive.model_copy(update=dict(cues=reserved))
        return drive


__all__ = ['Decision', 'LiveDecisionError', 'live_tool', '_TOP_LEVEL_SIBLING_ORDER']
