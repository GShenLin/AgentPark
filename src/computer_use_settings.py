"""Per-project Computer Use defaults. Only provider references live in this document."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.local_model_bindings import model_path


FILENAME = 'computer-use.local.json'


class SettingsModel(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, str_strip_whitespace=True)


class Role(SettingsModel):
    source: Literal['auto', 'agent', 'actor', 'custom']
    provider_id: str = ''
    model: str = ''
    reasoning_effort: Literal['', 'none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra'] = ''

    @model_validator(mode='after')
    def check(self):
        if self.source == 'custom':
            if not self.provider_id or not self.model:
                raise ValueError('A custom role requires both provider_id and model.')
        elif self.provider_id or self.model:
            raise ValueError('Only custom roles may specify a provider or model.')
        return self


class ComputerUseSettings(SettingsModel):
    complex_mission: bool = False
    ov25_observer: bool = False
    director_profile: str = Field(default='ComputerUseDirector', pattern=r'^[A-Za-z0-9_-]+$')
    director: Role = Role(source='auto')
    director_interval_sec: int = Field(default=30, ge=1)
    replay_frames: int = Field(default=8, ge=2, le=32)
    memory_depth: int = Field(default=5, ge=1)
    memory_space: str = Field(default='default', min_length=1, max_length=64, pattern=r'^[\w-]+$')
    review_grace_sec: int = Field(default=120, ge=0)
    actor: Role = Role(source='auto')
    verifier: Role = Role(source='auto')
    planner: Role = Role(source='actor')
    review: Role = Role(source='actor')
    research: Role = Role(source='agent')
    assistance: Literal['auto', 'parallel', 'off'] = 'auto'
    desktop_steps: int = Field(default=12, ge=1)
    game_steps: int | None = Field(default=None, ge=1)
    progress_timeout_sec: int | None = Field(default=None, ge=1)
    enable_hud: bool = True
    use_websocket: bool = True
    stream_steps: bool = True
    tracker_backend: Literal['auto', 'vittrack', 'correlation'] = 'auto'
    coast_ms: int = Field(default=400, ge=0, le=1500)
    pitch_enabled: bool = True
    auto_calibrate: bool = True
    stuck_detection: bool = True
    threat_detection: bool = False
    auto_learn: bool = False
    rounds: int = Field(default=1, ge=1)
    round_sec: int | None = Field(default=None, ge=5)

    @model_validator(mode='after')
    def check(self):
        if self.actor.source == 'actor':
            raise ValueError('Actor cannot inherit itself.')
        if any(r.source == 'auto' for r in (self.planner, self.review, self.research)):
            raise ValueError('Automatic selection is available for actor, director and verifier only.')
        if self.assistance == 'off' and (self.auto_learn or self.progress_timeout_sec is not None):
            raise ValueError('Learning and progress monitoring require parallel verification.')
        return self


def load_computer_use_settings() -> ComputerUseSettings:
    path = model_path(FILENAME)
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return ComputerUseSettings()
    return ComputerUseSettings.model_validate_json(data)
