"""Separate a durable route or tactical plan from frame decisions and the retrospective diagnosis."""
from __future__ import annotations

from typing import Literal

from pydantic import Field

from ...realtime.policy import Contract
from .contracts import Stage


class Plan(Contract):
    anchor: str = Field(min_length=1, max_length=240)
    confidence: Literal['unknown', 'partial', 'matched']
    rejected_path: str = Field(max_length=240)
    next_stage: Stage
    later: list[str] = Field(max_length=5)
    decisive_evidence: str = Field(min_length=1, max_length=360)

