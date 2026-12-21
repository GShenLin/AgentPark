from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, Protocol

if TYPE_CHECKING:
    from .realtime.scheduler import ReflexDevice
    from .timed_input import InputDevice


class ComputerUseError(ValueError):
    """An action cannot safely use the supplied desktop observation."""


class ForegroundLost(ComputerUseError):
    """The previously verified target ceased being the foreground window."""


class ControlBusy(ComputerUseError):
    """An otherwise valid edge would collide with an existing hold or shortcut modifier."""


class RegionOriginError(ComputerUseError):
    """The crop origin can be corrected without consuming the observation."""


class PointerAreaError(ComputerUseError):
    """The shared pointer cannot be used inside the authorized view."""


@dataclass(frozen=True)
class PointerPoint:
    role: Literal['click', 'scroll', 'start', 'end', 'move']
    screen_x: int
    screen_y: int


@dataclass(frozen=True)
class PointerFeedback:
    """Coordinates sent by the backend, not inferred targets or proof of a hit."""
    points: tuple[PointerPoint, ...]


@dataclass
class Observation:
    owner: str
    window: dict
    rect: tuple[int, int, int, int]
    elements: list[dict]
    focus: list[int] | None
    created: float
    generation: int
    has_image: bool
    native_focus: dict | None
    refresh_window: dict
    options: dict
    image_width: int = 0
    image_height: int = 0
    thumbnail: bytes | None = None
    transient_ids: tuple[int, ...] = ()
    reference_image: bytes | None = None
    root_id: tuple[int, ...] | None = None
    reference_error: str | None = None


class DesktopBackend(Protocol):
    """OS operations; the service owns observation lifetime and serialization."""

    def list_windows(self) -> list[dict]: ...
    def list_apps(self) -> list[dict]: ...
    def resolve(self, window: dict) -> dict: ...
    def rectangle(self, window: dict) -> tuple[int, int, int, int]: ...
    def observe(self, window: dict, include_text: bool, max_elements: int, cancel: Any) -> dict: ...
    def capture(self, window: dict, cancel: Any, mode: str): ...
    def activate(self, window: dict) -> None: ...
    def launch(self, app: str) -> None: ...
    def timed_device(self, window: dict, observation: Observation, keys: set[str]) -> InputDevice: ...
    def reflex_device(self, window: dict, observation: Observation) -> ReflexDevice: ...
    def act(self, action: str, window: dict, observation: Observation, args: dict, cancel: Any) -> PointerFeedback | None: ...


def integer(value, name, minimum=None, maximum=None):
    if isinstance(value, bool) or not isinstance(value, int):
        raise ComputerUseError(f'{name} must be an integer')
    if minimum is not None and value < minimum or maximum is not None and value > maximum:
        raise ComputerUseError(f'{name} is outside the supported range')
    return value


class PatternUnavailable(ComputerUseError):
    """The UIA provider explicitly does not implement the requested pattern."""
