"""Per-project Computer Use defaults. Only provider references live in this document."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.local_model_bindings import model_path

FILENAME = 'computer-use.local.json'


class ComputerUseMcpSettings(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, str_strip_whitespace=True)

    server_name: str = Field(default='agentpark-computer-use', min_length=1, max_length=64)
    default_image_profile: Literal['fast', 'balanced', 'crisp'] = 'fast'
    max_image_width: int = Field(default=960, ge=320, le=1920)
    jpeg_quality: int = Field(default=74, ge=40, le=95)
    return_screenshot_on_act: bool = True
    idle_session_timeout_sec: int = Field(default=300, ge=30, le=3600)
    default_record_fps: int = Field(default=30, ge=10, le=60)
    default_record_width: int = Field(default=1280, ge=640, le=1920)
    allowed_controls: Literal['all', 'keyboard_mouse_safe'] = 'all'


class ComputerUseComplexSettings(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, str_strip_whitespace=True)

    server_name: str = Field(default='agentpark-computer-use-complex', min_length=1, max_length=64)
    coach_provider_id: str = ''
    coach_model: str = ''
    coach_reasoning_effort: Literal['', 'none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max'] = 'medium'
    max_rounds: int = Field(default=12, ge=1, le=50)
    round_review_sec: int = Field(default=18, ge=5, le=120)
    flight_recorder_sec: int = Field(default=15, ge=5, le=60)
    max_keyframes_per_review: int = Field(default=4, ge=1, le=8)
    auto_record_video: bool = False
    verify_completion: bool = True

    @model_validator(mode='after')
    def _check_coach_pair(self) -> ComputerUseComplexSettings:
        if bool(self.coach_provider_id) != bool(self.coach_model):
            raise ValueError('Specify both coach_provider_id and coach_model, or leave both empty to follow Actor.')
        return self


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
    mcp: ComputerUseMcpSettings = Field(default_factory=ComputerUseMcpSettings)
    complex: ComputerUseComplexSettings = Field(default_factory=ComputerUseComplexSettings)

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
