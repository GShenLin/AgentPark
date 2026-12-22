from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Literal, Protocol


@dataclass(frozen=True)
class HarnessDescriptor:
    id: str
    name: str
    node_type: str
    package: str
    executable: str
    transport: str
    homepage: str
    session_support: str
    installation: Literal["npm", "hermes-python", "antigravity-native", "builtin", "external"] = "npm"
    acp_args: tuple[str, ...] | None = None


@dataclass(frozen=True)
class HarnessContext:
    config_path: str
    node_directory: str
    values: dict


@dataclass(frozen=True)
class HarnessResult:
    text: str
    metadata: dict


class HarnessTurnError(RuntimeError):
    """Turn-level model/provider error where the resident CLI process remains healthy."""


class HarnessDetachRequested(Exception):
    """Control-plane detach requested (e.g. server restart); keep Broker child alive."""


class AcpStatePersistError(RuntimeError):
    """Raised when persisting ACP session state/journal fails while the Broker child remains healthy."""


class HarnessAdapter(Protocol):
    def prepare(self, context: HarnessContext) -> object: ...
    def is_alive(self) -> bool: ...
    def close(self) -> None: ...
    def run(self, text: str, context: HarnessContext) -> HarnessResult: ...


EventHandler = Callable[[dict], None]
