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
    region: Box = Field(description='ROI in screenshot pixels to monitor at 60Hz.')
    trigger: Literal['red_flash', 'blue_flash', 'purple_flash', 'gold_flash', 'white_flash', 'bright_spike', 'bar_below'] = Field(
        description='Visual trigger: flash/spike burst OR bar_below (horizontal bright bar fill < threshold).'
    )
    threshold: float = Field(default=0.14, ge=0.002, le=0.95, description='Match ratio threshold (or bar fill threshold for bar_below).')
    control: LiveButton = Field(description='Immediate defensive/reaction/heal control to press.')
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
        max_length=6,
        description='Optional list of up to 6 60Hz local pixel triggers (e.g. red/blue/purple/white flash, bar_below).',
    )
    keep_reflexes: bool = Field(
        default=False,
        description='Set true to keep previously configured 60Hz reflexes without repeating them in JSON.',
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
        if self.reflex:
            if self.reflex.control not in allowed:
                raise ComputerUseError(f'Reflex control "{self.reflex.control}" is not authorized.')
            for act in self.reflex.followup:
                if act.control not in allowed:
                    raise ComputerUseError(f'Reflex followup control "{act.control}" is not authorized.')
        for rfx in self.reflexes:
            if rfx.control not in allowed:
                raise ComputerUseError(f'Reflex control "{rfx.control}" is not authorized.')
            for act in rfx.followup:
                if act.control not in allowed:
                    raise ComputerUseError(f'Reflex followup control "{act.control}" is not authorized.')

    def all_reflexes(self) -> tuple[LocalReflex, ...]:
        items: list[LocalReflex] = []
        if self.reflex is not None:
            items.append(self.reflex)
        items.extend(self.reflexes)
        return tuple(items[:6])


@dataclass
class InputSummary:
    elapsed_ms: int = 0
    held_move: tuple[str, ...] = ()
    dispatched: list[str] = field(default_factory=list)
    camera_dx_sent: int = 0
    camera_dy_sent: int = 0
    reflex_triggers: int = 0
    reflex_log: list[str] = field(default_factory=list)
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


def inline_schema(model: type[BaseModel]) -> dict[str, Any]:
    """Produce a flat JSON schema without $defs/$ref for strict function-calling."""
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
            out['required'] = list(out['properties'].keys())
        return out

    return resolve(raw)
