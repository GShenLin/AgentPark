"""Per-project Computer Use defaults. Only provider references live in this document."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.local_model_bindings import model_path

FILENAME = 'computer-use.local.json'


class ComputerUseSettings(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, str_strip_whitespace=True)

    provider_id: str = ''
    model: str = ''
    reasoning_effort: Literal['', 'none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max'] = 'low'
    desktop_steps: int = Field(default=12, ge=1, le=100)
    game_steps: int | None = Field(default=None, ge=1)
    enable_hud: bool = True
    use_websocket: bool = True
    stream_steps: bool = True
    live_review_interval_ms: int = Field(default=250, ge=100, le=2000)

    @model_validator(mode='after')
    def _check_provider_pair(self) -> ComputerUseSettings:
        if bool(self.provider_id) != bool(self.model):
            raise ValueError('Specify both provider_id and model, or leave both empty for automatic selection.')
        return self


def load_computer_use_settings() -> ComputerUseSettings:
    path = model_path(FILENAME)
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return ComputerUseSettings()
    return ComputerUseSettings.model_validate_json(data)
