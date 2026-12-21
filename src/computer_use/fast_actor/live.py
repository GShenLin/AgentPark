"""Actor policy choices and control-scoped wire schema for continuous play."""
from __future__ import annotations

from copy import deepcopy
from functools import lru_cache
from typing import Literal

from pydantic import Field, model_validator

from ..contracts import ComputerUseError
from ..realtime.action_space import ActionChunk
from ..realtime.drive import Drive
from ..realtime.icon_watch import IconSample, IconWatch
from ..realtime.interception import Intercept
from ..realtime.move_clock import GuardPlan
from ..realtime.move_playbook import CounterProposal
from ..realtime.policy import Contract, inline_schema
from ..realtime.short_horizon import Trial
from .live_memory import Recall
from .spatial import MapObservation


class LiveDecisionError(ComputerUseError):
    """A policy references state that is absent from the current review."""


class Decision(Contract):
    kind: Literal['drive', 'maintain', 'recall', 'done', 'debrief', 'blocked', 'needs_confirmation']
    summary: str = Field(min_length=1, max_length=240)
    drive: Drive | None = Field(default=None, description=(
        'Locomotion/view/chunk/cues ONLY. NEVER nest guard, defer_guard, on_loss, intercept, arm_now, '
        'reserve_cues, reuse_cues, or move_counters inside drive — place them at TOP LEVEL alongside kind and drive.'))
    recall: Recall | None = None
    lesson: int | None = Field(default=None, ge=1, description='ID of the prior plan you apply here.')
    study_controls: bool = Field(default=False, description=(
        'Save THIS visible instruction page for full label recognition after release, even when leaving now.'))
    used_advice: bool = Field(default=False, description='Your choice actually uses the newly delivered optional note.')
    independent_chunk: bool = Field(default=False, description=(
        'A chunk issued while measuring a target inherits its confirmed loss condition. Set true only '
        'for independent actions that should continue unchanged after this target disappears.'))
    trial: Trial | None = None
    defer_prompt: bool = Field(default=False, description='Disable short-Actor keycap responses for this drive.')
    defer_guard: bool = Field(default=False, description=(
        'Disable short-horizon guard experiments for this policy. Mutually exclusive with guard.'))
    guard: GuardPlan | None = Field(default=None, description=(
        'Default timing experiment for recognized attacks without a dedicated per-move counter. Choose control, '
        'hold and acceptable lead range. Local experiments optimize within your bounds.'))
    move_counters: list[CounterProposal] = Field(default_factory=list, max_length=4, description=(
        'Author or update dedicated per-move single- or multi-beat counters (e.g. beat 0 at_ms=0 block, '
        'beat 1 at_ms=340 dodge) bound to specific move_id values in the move catalog.'))
    adopt_counters: list[int] = Field(default_factory=list, max_length=8, description=(
        'Authorize proposed per-move counters by move_id from counter_proposals so they execute immediately.'))
    intercept: Intercept | None = Field(default=None, description=(
        'Local response to moving tracks projected to enter your chosen zone on fresh frames. '
        'Optional after_clear only after a completed response and two clear samples. This drive only.'))
    reuse_intercept: bool = Field(default=False, description=(
        'Re-arm the displayed intercept plan on new evidence only. Omit intercept.'))
    on_loss: ActionChunk | None = Field(default=None, description=(
        'One finite response (repeat MUST be false) on the next confirmed player meter drop. '
        'ONLY valid with kind=drive or kind=recall — omit completely on maintain, debrief, done, or blocked. '
        'This reacts after a measured loss, it does not predict the first hit.'))
    if_obstructed: ActionChunk | None = Field(default=None, description=(
        'Alternative finite chunk you choose for this drive ONLY if the concurrent verifier already '
        'confirms obstruction in THIS frame. Replaces drive.chunk. No waiting.'))
    remember_icons: list[IconSample] = Field(default_factory=list, max_length=8, description=(
        'Save distinct visible symbols from this review by new name for icon_watch. Local to this viewport.'))
    take_over: bool = Field(default=False, description=(
        'End the observed active_reaction now and apply this drive or recall. '
        'Keep the rule for future events. Does not withdraw a newer response.'))
    keep_trigger: bool = Field(default=False, description=(
        'With a new drive, preserve the currently armed_entry trigger, its response and cues. '
        'Only before onset. Do not include a new trigger or cues.'))
    reuse_icons: bool = Field(default=False, description=(
        'Repeat only the previous icon_watch with this new drive. Omit drive.icon_watch.'))
    reuse_cues: bool = Field(default=False, description=(
        'Use available_cues from the earlier run with this drive. Add reserve_cues=true to keep them.'))
    arm_now: list[int] = Field(default_factory=list, max_length=8, description=(
        'Unique IDs for drive/recall only. Excludes keep_trigger and reuse_cues. Arm now without the historical gauge '
        'gate, retaining visual conditions and responses. Set reserve_cues to retain across drives.'))
    reserve_cues: bool = Field(default=False, description=(
        'Keep these cues across drives. Save [] to clear. '
        'Otherwise a drive without its own cues inherits the saved reactions.'))
    map_view: MapObservation | None = Field(default=None, description=(
        'On the current flat map only, record your position before acting. Reuse the same surface name.'))

    @model_validator(mode='after')
    def check(self):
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
        return self

    def resolve(self, records, available, reserved, *, armed=None, prior_watch: IconWatch | None = None):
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


def live_tool(controls, records=0, saved_cues=False, *, learning=False, trials=(), lesson=0, advice=False,
              meter=False, reusable_intercept=False, signals=(), counter_ids=(), in_combat=True):
    tool = deepcopy(_live_tool_schema(tuple(controls), records, saved_cues, learning, tuple(trials), lesson))
    if not meter:
        tool['parameters']['properties'].pop('on_loss', None)
    if not reusable_intercept or 'intercept' not in tool['parameters']['properties']:
        tool['parameters']['properties'].pop('reuse_intercept')
    if not in_combat:
        # Pure non-combat traversal keeps recall/on_gauge/cues/arm_now/on_loss/intercept/guard ready
        # for immediate arena entry, while trimming heavy mid-combat schemas (move_counters/on_no_depletion).
        props = tool['parameters']['properties']
        props.pop('move_counters', None)
        props['drive']['properties'].pop('on_no_depletion', None)
    if signals and learning:
        select = tool['parameters']['properties']['arm_now']
        select.update(uniqueItems=True, maxItems=min(len(signals), 8))
        select['items']['enum'] = list(signals)
    else:
        tool['parameters']['properties'].pop('arm_now')
    if counter_ids and learning:
        adopt = tool['parameters']['properties']['adopt_counters']
        adopt.update(uniqueItems=True, maxItems=min(len(counter_ids), 8))
        adopt['items']['enum'] = list(counter_ids)
    else:
        tool['parameters']['properties'].pop('adopt_counters', None)
    if learning and advice:
        tool['parameters']['required'].append('used_advice')
    return tool


@lru_cache(maxsize=16)
def _live_tool_schema(controls: tuple[str, ...], records: int, saved_cues: bool, learning: bool,
                      trials: tuple[int, ...], lesson: int):
    schema = inline_schema(Decision)
    drive = inline_schema(Drive)
    props = drive['properties']
    keys = [key for key in props['keys']['items']['enum'] if key in controls]
    if keys:
        props['keys']['items']['enum'] = keys
    else:
        props['keys'] = dict(type='array', maxItems=0, items=dict(type='string'))
        props.pop('keys_ms')
        props.pop('travel')
        props.pop('on_stillness')
        props.pop('stillness_yaw', None)
        props.pop('stillness_resume', None)
    buttons = [k for k in controls if k.startswith('mouse_')]
    if buttons:
        props['button'] = dict(type='string', enum=buttons)
    else:
        for key in ('button', 'hold_ms', 'interval_ms'):
            del props[key]
    if 'move_relative' not in controls:
        props['view'] = dict(type='string', enum=['pan'])
        for key in ('target', 'yaw', 'pan_ms', 'pitch', 'pitch_enabled', 'turns', 'stillness_yaw'):
            props.pop(key, None)
    chunk_allowed = [c for c in controls if c != 'move_relative']
    fields = schema['properties']
    if not learning:
        fields['kind']['enum'].remove('debrief')
        fields.pop('used_advice')
        fields.pop('study_controls')
        fields.pop('defer_guard')
        fields.pop('defer_prompt')
    if not (learning and lesson):
        fields.pop('lesson')
    else:
        fields['lesson'] = dict(type='integer', enum=[lesson], description='If applying the previous plan, cite its ID.')
    for name in ('trial', 'if_obstructed', 'on_loss', 'intercept', 'guard', 'move_counters'):
        if not (learning and chunk_allowed) or (name == 'trial' and not trials):
            fields.pop(name, None)
        else:
            _restrict_controls(fields[name], chunk_allowed)
    if not (learning and chunk_allowed):
        fields.pop('adopt_counters', None)
    if 'trial' in fields:
        fields['trial'] = inline_schema(Trial)
        fields['trial']['properties']['rule']['enum'] = list(trials)
        _restrict_controls(fields['trial'], chunk_allowed)
    if keys:
        _restrict_controls(props['on_stillness'], chunk_allowed)
    if not (saved_cues and chunk_allowed):
        schema['properties'].pop('reuse_cues')
    if not chunk_allowed:
        schema['properties'].pop('reserve_cues')
        schema['properties'].pop('reuse_icons')
        schema['properties'].pop('keep_trigger')
        props.pop('chunk_wait_ms')
        fields.pop('independent_chunk')
    for name in ('chunk', 'watch', 'icon_watch', 'cues', 'on_gauge', 'on_no_depletion'):
        if chunk_allowed:
            _restrict_controls(props[name], chunk_allowed)
        else:
            del props[name]
    schema['properties']['drive'] = drive
    if records and chunk_allowed:
        choice = inline_schema(Recall)
        choice['properties']['slot']['maximum'] = records - 1
        _restrict_controls(choice, chunk_allowed)
        schema['properties']['recall'] = choice
    else:
        schema['properties'].pop('recall')
        schema['properties']['kind']['enum'].remove('recall')
    return dict(type='function', name='live_game', strict=False, parameters=schema,
                description='Update ongoing game controls from this viewport, or end the session.')


def _restrict_controls(node, allowed):
    if isinstance(node, dict):
        fields = node.get('properties', {})
        for key in ('control', 'fallback_control'):
            if key in fields:
                node_k = fields[key]
                if 'anyOf' in node_k:
                    for branch in node_k['anyOf']:
                        if isinstance(branch, dict) and branch.get('type') == 'string':
                            branch['enum'] = allowed
                elif node_k.get('type') == 'string':
                    node_k['enum'] = allowed
        for key in ('companion', 'fallback_companion'):
            if key in fields:
                comp = fields[key]
                if 'anyOf' in comp:
                    for branch in comp['anyOf']:
                        if isinstance(branch, dict) and branch.get('type') == 'string':
                            branch['enum'] = allowed
                elif comp.get('type') == 'string':
                    comp['enum'] = allowed
        for child in node.values():
            _restrict_controls(child, allowed)
    elif isinstance(node, list):
        for child in node:
            _restrict_controls(child, allowed)
