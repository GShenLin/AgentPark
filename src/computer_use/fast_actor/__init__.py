"""Streamlined FastDesktopActor visual desktop and real-time gameplay engine."""
from .contracts import (
    ActorMode,
    DEFAULT_FAST_MODEL,
    DEFAULT_FAST_PROVIDER,
    FastActorConfig,
    FastActorDecision,
    FastActorResult,
    FastVisionClient,
    GoalCheckResult,
    LiveDecision,
    SteeringQueue,
)
from .loop import FastDesktopActor
from .vision_client import OpenAIResponsesFastVisionClient

__all__ = [
    'ActorMode',
    'DEFAULT_FAST_MODEL',
    'DEFAULT_FAST_PROVIDER',
    'FastActorConfig',
    'FastActorDecision',
    'FastActorResult',
    'FastDesktopActor',
    'FastVisionClient',
    'GoalCheckResult',
    'LiveDecision',
    'OpenAIResponsesFastVisionClient',
    'SteeringQueue',
]
