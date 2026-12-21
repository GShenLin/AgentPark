"""Fast-Brain / Slow-Brain visual desktop execution engine."""
from .contracts import (
    DEFAULT_FAST_MODEL,
    DEFAULT_FAST_PROVIDER,
    FastActorConfig,
    FastActorDecision,
    FastActorResult,
    FastVisionClient,
    SteeringQueue,
)
from .loop import FastDesktopActor
from .vision_client import OpenAIResponsesFastVisionClient

__all__ = [
    'DEFAULT_FAST_MODEL',
    'DEFAULT_FAST_PROVIDER',
    'FastActorConfig',
    'FastActorDecision',
    'FastActorResult',
    'FastDesktopActor',
    'FastVisionClient',
    'OpenAIResponsesFastVisionClient',
    'SteeringQueue',
]
