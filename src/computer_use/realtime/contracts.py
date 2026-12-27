"""Strict contracts for the streamlined 125Hz real-time gameplay layer."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..contracts import ComputerUseError

LIVE_MOVEMENT_KEYS: tuple[str, ...] = ('w', 'a', 's', 'd')
LIVE_KEYS: tuple[str, ...] = (
    'w', 'a', 's', 'd',
    'space', 'shift', 'ctrl',
    'e', 'f', 'q', 'r', 't', 'c', 'v', 'z', 'x',
    'tab', 'esc', '1', '2', '3', '4',
    'enter', 'up', 'down', 'left', 'right',
)
LIVE_MOUSE_BUTTONS: tuple[str, ...] = ('mouse_left', 'mouse_right', 'mouse_middle')
LIVE_ALL_CONTROLS: tuple[str, ...] = (*LIVE_KEYS, *LIVE_MOUSE_BUTTONS, 'move_relative')

LiveKey = Literal[
    'w', 'a', 's', 'd',
    'space', 'shift', 'ctrl',
    'e', 'f', 'q', 'r', 't', 'c', 'v', 'z', 'x',
    'tab', 'esc', '1', '2', '3', '4',
    'enter', 'up', 'down', 'left', 'right',
]
LiveButton = Literal[
    'w', 'a', 's', 'd',
    'space', 'shift', 'ctrl',
    'e', 'f', 'q', 'r', 't', 'c', 'v', 'z', 'x',
    'tab', 'esc', '1', '2', '3', '4',
    'enter', 'up', 'down', 'left', 'right',
    'mouse_left', 'mouse_right', 'mouse_middle',
]
LiveControl = Literal[
    'w', 'a', 's', 'd',
    'space', 'shift', 'ctrl',
    'e', 'f', 'q', 'r', 't', 'c', 'v', 'z', 'x',
    'tab', 'esc', '1', '2', '3', '4',
    'enter', 'up', 'down', 'left', 'right',
    'mouse_left', 'mouse_right', 'mouse_middle',
    'move_relative',
]


class Contract(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)


class Box(Contract):
    x: int = Field(ge=0)
    y: int = Field(ge=0)
    width: int = Field(ge=1)
    height: int = Field(ge=1)

    def check(self, max_w: int, max_h: int) -> None:
        if self.x + self.width > max_w or self.y + self.height > max_h:
            raise ComputerUseError(
                f'Box ({self.x},{self.y},{self.width}x{self.height}) exceeds {max_w}x{max_h}.'
            )

    def contains(self, x: int, y: int) -> bool:
        return self.x <= x < self.x + self.width and self.y <= y < self.y + self.height

    @property
    def center(self) -> tuple[int, int]:
        return self.x + self.width // 2, self.y + self.height // 2

    def clamp(self, max_w: int, max_h: int) -> Box:
        x = max(0, min(self.x, max_w - 1))
        y = max(0, min(self.y, max_h - 1))
        w = max(1, min(self.width, max_w - x))
        h = max(1, min(self.height, max_h - y))
        return Box(x=x, y=y, width=w, height=h)


class TimedAction(Contract):
    control: LiveButton = Field(description='Keyboard key or mouse button to press.')
    at_ms: int = Field(default=0, ge=0, le=5000, description='Start offset in ms from policy start.')
    duration_ms: int = Field(default=90, ge=30, le=2500, description='Hold duration in ms.')


class LocalReflex(Contract):
    name: str = Field(default='', max_length=32, description='Optional rule name for telemetry and SubPolicy.allow_reflexes.')
    region: Box = Field(description='ROI in screenshot pixels to monitor at 60Hz.')
    trigger: Literal[
        'red_flash', 'blue_flash', 'purple_flash', 'gold_flash', 'white_flash',
        'bright_spike', 'bar_below', 'luma_below',
    ] = Field(
        description='Visual trigger: flash/spike burst, bar_below (bar fill < threshold), or luma_below (ROI brightness < threshold).'
    )
    threshold: float = Field(default=0.14, ge=0.002, le=0.95, description='Match ratio, bar fill, or normalized luma threshold.')
    control: LiveButton | None = Field(default=None, description='Immediate control to press (optional when switch_mode is set).')
    switch_mode: str | None = Field(default=None, max_length=32, description='Optional named SubPolicy in LivePolicy.modes to enter at 60Hz.')
    delay_ms: int = Field(default=0, ge=0, le=600, description='Optional ms delay after visual flash before pressing (to match parry/dodge impact timing).')
    hold_ms: int = Field(default=120, ge=40, le=800)
    cooldown_ms: int = Field(default=450, ge=150, le=8000)
    pause_actions_ms: int = Field(
        default=0,
        ge=0,
        le=2000,
        description='Optional ms to pause combat actions after trigger (e.g. 950ms so a heal animation completes).',
    )
    followup: list[TimedAction] = Field(
        default_factory=list,
        max_length=4,
        description='Optional short counter-attack chain (relative to reflex release) run immediately after a parry/dodge.',
    )
    gate_region: Box | None = Field(default=None, description='Optional secondary HUD bar ROI that must satisfy gate_bar_below to allow firing.')
    gate_bar_below: float | None = Field(default=None, ge=0.0, le=1.0, description='Maximum fill ratio on gate_region required for this reflex to fire.')
    active_when_bar_region: Box | None = Field(
        default=None,
        description='Optional HUD bar ROI that must be visibly present (bar-like fill) for this reflex to be active (auto-arms in combat, auto-mutes out of combat).',
    )

    @model_validator(mode='after')
    def _validate_reflex(self) -> Self:
        if self.control is None and not self.switch_mode:
            raise ValueError('LocalReflex requires either control or switch_mode.')
        if (self.gate_region is None) != (self.gate_bar_below is None):
            raise ValueError('gate_region and gate_bar_below must be set together.')
        if self.trigger == 'bar_below' and self.switch_mode:
            # Prevent double-consuming scarce recovery/buff resources before the bar finishes refilling.
            self.cooldown_ms = max(self.cooldown_ms, 3200)
        return self


class SubPolicy(Contract):
    """Named tactical sub-policy switched into at 60Hz by a LocalReflex (e.g. burst, heal, dark_evade)."""

    move: list[Literal['w', 'a', 's', 'd', 'shift']] = Field(default_factory=list, max_length=3)
    move_ms: int | None = Field(default=None, ge=0, le=4000)
    opening_actions: list[TimedAction] = Field(default_factory=list, max_length=4)
    actions: list[TimedAction] = Field(default_factory=list, max_length=10)
    repeat: bool = Field(default=True)
    repeat_gap_ms: int = Field(default=60, ge=0, le=1000)
    duration_ms: int | None = Field(default=None, ge=100, le=20000, description='Auto-return timeout in ms.')
    min_duration_ms: int = Field(default=0, ge=0, le=10000, description='Minimum ms before return_when can exit.')
    return_when: Literal['never', 'luma_above', 'bar_above', 'actions_done'] = Field(
        default='never',
        description='Optional 60Hz visual or action-completion exit condition returning to base policy.',
    )
    return_region: Box | None = Field(default=None, description='ROI for return_when (required for luma_above/bar_above).')
    return_threshold: float = Field(default=0.12, ge=0.002, le=0.98)
    return_hold_ms: int = Field(default=0, ge=0, le=5000, description='Continuous ms return_when must hold before exiting.')
    allow_reflexes: list[str] = Field(
        default_factory=list,
        max_length=8,
        description='Reflex names/triggers allowed while active; empty allows all except re-entering this same mode.',
    )
    priority: int = Field(default=0, ge=0, le=10, description='Higher priority can preempt lower-priority active modes.')

    def action_chain_ms(self) -> int:
        """Return total scheduled duration in ms of opening_actions + actions."""
        open_end = max(((a.at_ms + a.duration_ms) for a in self.opening_actions), default=0)
        act_end = max(((a.at_ms + a.duration_ms) for a in self.actions), default=0)
        if open_end > 0 and act_end > 0:
            return open_end + 40 + act_end
        return max(open_end, act_end)

    @model_validator(mode='after')
    def _validate_subpolicy(self) -> Self:
        if len(set(self.move)) != len(self.move):
            raise ValueError('move keys must be distinct.')
        if 'w' in self.move and 's' in self.move:
            raise ValueError('Cannot hold both w and s simultaneously.')
        if 'a' in self.move and 'd' in self.move:
            raise ValueError('Cannot hold both a and d simultaneously.')
        if not self.move and self.move_ms == 0:
            self.move_ms = None
        if self.return_when in ('luma_above', 'bar_above') and self.return_region is None:
            raise ValueError('return_region is required when return_when is luma_above or bar_above.')
        if not self.repeat and self.duration_ms is not None:
            chain_ms = self.action_chain_ms()
            if chain_ms > 0:
                self.duration_ms = max(self.duration_ms, min(20000, chain_ms + 450))
        return self

    def check_controls(self, allowed: frozenset[str]) -> None:
        for key in self.move:
            if key not in allowed:
                raise ComputerUseError(f'SubPolicy movement key "{key}" is not authorized.')
        for action in (*self.opening_actions, *self.actions):
            if action.control not in allowed:
                raise ComputerUseError(f'SubPolicy action control "{action.control}" is not authorized.')


class LivePolicy(Contract):
    move: list[Literal['w', 'a', 's', 'd', 'shift']] = Field(
        default_factory=list,
        max_length=3,
        description='Movement keys to hold (e.g. ["w"], ["w","shift"], ["a"]). Empty stops walking.',
    )
    move_ms: int | None = Field(
        default=None,
        ge=0,
        le=4000,
        description='Optional ms to hold move keys before releasing (use e.g. 400-900ms when approaching; null holds continuously).',
    )
    camera_dx: int = Field(default=0, ge=-1600, le=1600, description='Horizontal mouse turn (+right, -left).')
    camera_dy: int = Field(default=0, ge=-800, le=800, description='Vertical mouse turn (+down, -up).')
    camera_ms: int = Field(default=180, ge=0, le=1500, description='Duration in ms to spread camera turn.')
    opening_actions: list[TimedAction] = Field(
        default_factory=list,
        max_length=4,
        description='Optional one-shot actions (e.g. lock-on mouse_middle or heal r) that run ONCE before repeating actions start.',
    )
    actions: list[TimedAction] = Field(
        default_factory=list,
        max_length=10,
        description='Timed attack/dodge/block/skill/interact inputs on the policy clock.',
    )
    repeat: bool = Field(
        default=False,
        description='Loop actions continuously until the next policy arrives (ideal for combat chains).',
    )
    repeat_gap_ms: int = Field(default=80, ge=0, le=1000, description='Pause in ms between repeated action cycles.')
    reflex: LocalReflex | None = Field(
        default=None,
        description='Optional 60Hz local pixel trigger for instant parry/dodge/heal.',
    )
    reflexes: list[LocalReflex] = Field(
        default_factory=list,
        max_length=8,
        description='Optional list of up to 8 60Hz local pixel triggers (flashes, bar_below, luma_below, mode switches).',
    )
    keep_reflexes: bool = Field(
        default=False,
        description='Set true to keep previously configured 60Hz reflexes without repeating them in JSON.',
    )
    modes: dict[str, SubPolicy] = Field(
        default_factory=dict,
        description='Optional named tactical SubPolicies (up to 6) entered at 60Hz via LocalReflex.switch_mode.',
    )
    keep_modes: bool = Field(
        default=False,
        description='Set true to keep previously configured named modes without repeating them in JSON.',
    )
    review_after_ms: int = Field(
        default=280,
        ge=100,
        le=2000,
        description='Target ms before capturing the next frame for review.',
    )

    @model_validator(mode='after')
    def _validate_policy(self) -> Self:
        if len(set(self.move)) != len(self.move):
            raise ValueError('move keys must be distinct.')
        if 'w' in self.move and 's' in self.move:
            raise ValueError('Cannot hold both w and s simultaneously.')
        if 'a' in self.move and 'd' in self.move:
            raise ValueError('Cannot hold both a and d simultaneously.')
        if not self.move and self.move_ms == 0:
            self.move_ms = None
        if self.camera_ms < 40:
            self.camera_ms = 180
        if len(self.modes) > 6:
            raise ValueError('At most 6 named modes are allowed.')
        if self.modes and not self.keep_modes:
            for rfx in self.all_reflexes():
                if rfx.switch_mode and rfx.switch_mode not in self.modes:
                    raise ValueError(f'Reflex switch_mode "{rfx.switch_mode}" is not defined in modes.')
        return self

    def check_controls(self, allowed: frozenset[str]) -> None:
        for key in self.move:
            if key not in allowed:
                raise ComputerUseError(f'Movement key "{key}" is not authorized.')
        if (self.camera_dx or self.camera_dy) and 'move_relative' not in allowed:
            raise ComputerUseError('Camera turning (move_relative) is not authorized.')
        for action in (*self.opening_actions, *self.actions):
            if action.control not in allowed:
                raise ComputerUseError(f'Action control "{action.control}" is not authorized.')
        for rfx in self.all_reflexes():
            if rfx.control is not None and rfx.control not in allowed:
                raise ComputerUseError(f'Reflex control "{rfx.control}" is not authorized.')
            for act in rfx.followup:
                if act.control not in allowed:
                    raise ComputerUseError(f'Reflex followup control "{act.control}" is not authorized.')
        for sub in self.modes.values():
            sub.check_controls(allowed)

    def all_reflexes(self) -> tuple[LocalReflex, ...]:
        items: list[LocalReflex] = []
        if self.reflex is not None:
            items.append(self.reflex)
        items.extend(self.reflexes)
        return tuple(items[:8])


@dataclass
class InputSummary:
    elapsed_ms: int = 0
    held_move: tuple[str, ...] = ()
    dispatched: list[str] = field(default_factory=list)
    camera_dx_sent: int = 0
    camera_dy_sent: int = 0
    reflex_triggers: int = 0
    reflex_log: list[str] = field(default_factory=list)
    active_mode: str = ''
    mode_switches: list[str] = field(default_factory=list)
    player_yielded: list[str] = field(default_factory=list)
    focus_waits: int = 0

    def to_brief(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            'elapsed_ms': self.elapsed_ms,
            'held_move': list(self.held_move),
            'dispatched': self.dispatched[-12:],
        }
        if self.camera_dx_sent or self.camera_dy_sent:
            out['camera_sent'] = [self.camera_dx_sent, self.camera_dy_sent]
        if self.reflex_triggers:
            out['reflex_triggers'] = self.reflex_triggers
            out['reflex_log'] = self.reflex_log[-6:]
        if self.active_mode:
            out['active_mode'] = self.active_mode
        if self.mode_switches:
            out['mode_switches'] = self.mode_switches[-6:]
        if self.player_yielded:
            out['player_yielded'] = sorted(set(self.player_yielded))
        if self.focus_waits:
            out['focus_waits'] = self.focus_waits
        return out


class ReflexDevice(Protocol):
    def check(self) -> None: ...
    def key(self, key: str, down: bool) -> None: ...
    def relative(self, dx: int, dy: int) -> None: ...
    def limit_pointer(self, area: Box) -> None: ...
    def verify_reflex(self, control: str, area: Box | None, player_hold: str) -> bool: ...
    def reflex_edge(self, control: str, down: bool) -> None: ...
    def relinquish_reflex(self, control: str) -> None: ...


def inline_schema(model: type[BaseModel], *, require_all: bool = True) -> dict[str, Any]:
    """Produce a flat JSON schema without $defs/$ref for function-calling."""
    raw = model.model_json_schema()
    defs = raw.pop('$defs', {})

    def resolve(node: Any) -> Any:
        if isinstance(node, list):
            return [resolve(item) for item in node]
        if not isinstance(node, dict):
            return node
        if '$ref' in node:
            name = node['$ref'].rsplit('/', 1)[-1]
            merged = {k: v for k, v in node.items() if k != '$ref'}
            return resolve({**defs[name], **merged})
        out = {k: resolve(v) for k, v in node.items() if k != 'title'}
        if out.get('type') == 'object' and 'properties' in out:
            out['additionalProperties'] = False
            if require_all:
                out['required'] = list(out['properties'].keys())
        return out

    return resolve(raw)
