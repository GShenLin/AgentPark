"""A call-owned image sink. Server transports push directly; DataChannel transports hand frames to the call's client."""
from abc import ABC, abstractmethod
from collections.abc import Callable
from typing import Literal

from src.desktop_capture.contracts import CapturedFrame


class VoiceScreenSink(ABC):
    delivery_mode: Literal["server", "data_channel"] = "server"

    @abstractmethod
    def publish(self, session_id: str, frame: CapturedFrame, current: Callable[[], bool]) -> str:
        """Return the provider item ID once insertion is confirmed or queued for the call's channel."""

    @abstractmethod
    def close(self) -> None:
        """Close owned connections without ending the audio transport."""
