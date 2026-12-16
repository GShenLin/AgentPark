"""Immutable task envelope, mutable tuning, and frame-driven trigger state."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..contracts import ComputerUseError
from .capture import MAX_FRAME_AGE


class Contract(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid', frozen=True, allow_inf_nan=False)


class Box(Contract):
    x: int = Field(ge=0)
    y: int = Field(ge=0)
    width: int = Field(ge=12, le=2048)
    height: int = Field(ge=12, le=2048)

    def check(self, width: int, height: int):
        if self.x + self.width > width or self.y + self.height > height:
            raise ComputerUseError('Box outside reference image.')

    def crop(self, image):
        return image[self.y:self.y + self.height, self.x:self.x + self.width]

    def contains(self, x, y):
        return self.x <= x < self.x + self.width and self.y <= y < self.y + self.height


class Tuning(Contract):
    threshold: float = Field(default=.91, ge=.78, le=1)
    confirmations: int = Field(default=2, ge=1, le=10)
    cooldown_ms: int = Field(default=500, ge=150, le=10000)
    hold_ms: int = Field(default=110, ge=50, le=500)
    player_hold: Literal['w', 'a', 's', 'd', 'space', 'mouse_left', 'mouse_right', 'none'] = 'none'
    repeat: bool = False
    paused: bool = False

    @model_validator(mode='after')
    def timing(self):
        if self.cooldown_ms < self.hold_ms + 30:
            raise ValueError('Require at least 30 ms between holds.')
        return self


class Diagonal(Contract):
    """A second, perpendicular direction held only at the start of an approach."""
    key: Literal['w', 'a', 's', 'd']
    duration_ms: int = Field(ge=50)


class ApproachTurn(Contract):
    """One relative camera arc, in motion units, inside an authorized viewport."""
    area: Box
    dx: int = Field(ge=-500, le=500)
    dy: int = Field(ge=-500, le=500)
    duration_ms: int = Field(ge=50)
    at_ms: int = Field(default=0, ge=0)


class Approach(Contract):
    """One authorized movement segment. The scene anchor, not a missing target, permits movement."""
    key: Literal['w', 'a', 's', 'd']
    max_ms: int = Field(ge=100)
    overlap_ms: int = Field(default=0, ge=0, le=500)
    diagonal: Diagonal | None = None
    turn: ApproachTurn | None = None

    @property
    def keys(self):
        return (self.key, self.diagonal.key) if self.diagonal else (self.key,)

    @model_validator(mode='after')
    def validate_directions(self):
        if self.turn:
            if not (self.turn.dx or self.turn.dy):
                raise ValueError('Relative movement cannot be zero.')
            if self.turn.at_ms + self.turn.duration_ms > self.max_ms:
                raise ValueError('Turn cannot exceed the movement budget.')
        if self.diagonal:
            if (self.key in 'ws') == (self.diagonal.key in 'ws'):
                raise ValueError('Use perpendicular directions for diagonal movement.')
            if self.diagonal.duration_ms > self.max_ms:
                raise ValueError('Diagonal input cannot exceed the movement budget.')
        return self


class Policy(Contract):
    target: Box
    search: Box
    zone: Box
    anchor: Box | None = None
    approach: Approach | None = None
    control: Literal['space', 'e', 'f', 'w', 'a', 's', 'd', 'mouse_left', 'mouse_right']
    max_actions: int = Field(ge=1)
    scales: list[float] = Field(default_factory=lambda: [1.0], min_length=1, max_length=5)
    tuning: Tuning = Tuning()

    @model_validator(mode='after')
    def validate_approach(self):
        if self.approach and self.approach.turn and self.control.startswith('mouse_'):
            raise ValueError('A camera approach requires a keyboard interaction, not a mouse pulse.')
        if self.approach and (not self.anchor or self.control in self.approach.keys
                              or self.tuning.player_hold in self.approach.keys):
            raise ValueError('Approach requires a scene anchor and separate movement keys.')
        if self.approach and self.approach.overlap_ms > self.approach.max_ms:
            raise ValueError('Overlap cannot exceed the movement budget.')
        if self.tuning.player_hold == self.control:
            raise ValueError('Player hold and action must use different controls.')
        return self

    def validate_image(self, width, height):
        if self.approach and self.approach.turn:
            self.approach.turn.area.check(width, height)
        for box in (self.target, self.search, self.zone, self.anchor):
            if box is not None:
                box.check(width, height)
        if not (self.search.contains(self.zone.x, self.zone.y) and self.search.contains(
                self.zone.x+self.zone.width-1, self.zone.y+self.zone.height-1)):
            raise ComputerUseError('Activation zone must fit inside search.')
        if self.search.width * self.search.height > 1_200_000:
            raise ComputerUseError('Use a search area of at most 1.2 megapixels.')
        for scale in self.scales:
            if not .5 <= scale <= 2 or not (8 <= round(self.target.width*scale) <= self.search.width
                                            and 8 <= round(self.target.height*scale) <= self.search.height):
                raise ComputerUseError('Each scale must be 0.5..2, fit search, and retain at least 8x8 pixels.')


@dataclass(frozen=True)
class Match:
    score: float
    x: int
    y: int
    scale: float
    anchor_score: float | None


@dataclass(frozen=True)
class Signal:
    seq: int
    arrived: float
    captured: float
    revision: int
    match: Match
    controls: dict
    since: float | None
    streak: int
    scene_streak: int = 0


class Tracker:
    """No prediction across misses, capture gaps, distinct targets or policy revisions."""
    def __init__(self, policy: Policy | Box | None, *, max_frame_gap: float = MAX_FRAME_AGE):
        # For navigation the fixed scene anchor is the only tracked feature; live HWND-locked mode may omit anchor.
        if policy is None:
            self.anchor = self.target = self.zone = None
        elif isinstance(policy, Box):
            self.anchor = self.target = self.zone = policy
        else:
            self.anchor, self.target, self.zone = policy.anchor, policy.target, policy.zone
        self.max_frame_gap = max_frame_gap
        self.last: Signal | None = None

    def observe(self, seq, arrived, revision, match, controls, tuning: Tuning, *, captured: float):
        before = self.last
        scene = (not tuning.paused and controls['player_available']
                 and (self.anchor is None or
                      (match.anchor_score is not None and match.anchor_score >= tuning.threshold))
                 and (tuning.player_hold == 'none' or tuning.player_hold in controls['held']['player']))
        continuous = (before is not None and before.revision == revision
                      and 0 < arrived-before.arrived <= self.max_frame_gap
                      and 0 < captured-before.captured <= self.max_frame_gap)
        scene_streak = before.scene_streak + 1 if scene and continuous else int(scene)
        valid = scene and match.score >= tuning.threshold and (self.zone is None or self.zone.contains(match.x, match.y))
        same = (valid and continuous and before.streak
                and (self.target is None
                     or (abs(match.x-before.match.x) <= self.target.width * match.scale
                         and abs(match.y-before.match.y) <= self.target.height * match.scale)))
        self.last = Signal(seq, arrived, captured, revision, match, controls,
                           before.since if same else (arrived if valid else None),
                           before.streak + 1 if same else int(valid), scene_streak)
        return self.last


def inline_schema(contract: type[Contract]):
    # Resolve local refs before embedding this schema inside a larger tool schema.
    schema = contract.model_json_schema()
    definitions = schema.pop('$defs', {})

    def inline(item):
        if isinstance(item, list):
            return [inline(x) for x in item]
        if not isinstance(item, dict):
            return item
        if '$ref' in item:
            return inline(definitions[item['$ref'].split('/')[-1]])
        return {k: inline(v) for k, v in item.items() if k != 'title'}

    return inline(schema)
