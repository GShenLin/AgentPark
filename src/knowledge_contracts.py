"""Shared selection contract for Graph, Group, and Agent knowledge scopes."""
from __future__ import annotations

from typing import Annotated

from pydantic import BeforeValidator


def knowledge_ids(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or any(
        not isinstance(item, str) or not item.strip() or item != item.strip()
        for item in value
    ):
        raise ValueError("knowledge_ids must be a list of nonblank library IDs")
    return tuple(dict.fromkeys(value))


KnowledgeIds = Annotated[list[str], BeforeValidator(lambda value: list(knowledge_ids(value)))]

__all__ = ["KnowledgeIds", "knowledge_ids"]
