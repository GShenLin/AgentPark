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
    installation: Literal["npm", "hermes-python", "antigravity-native", "builtin"] = "npm"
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


class HarnessAdapter(Protocol):
    def prepare(self, context: HarnessContext) -> object: ...
    def is_alive(self) -> bool: ...
    def close(self) -> None: ...
    def run(self, text: str, context: HarnessContext) -> HarnessResult: ...


EventHandler = Callable[[dict], None]
