"""Translate model-facing memory references at the consolidation boundary."""
from __future__ import annotations

import re

from .contracts import MemoryContractError, encode, strict_object


_PERSISTED_POINTER = re.compile(r"\bmemory:([a-f0-9]{64})\b")
_MODEL_POINTER = re.compile(r"\bmemory:([A-Za-z0-9_-]+)\b")
_SOURCE_CHANGES = ("added", "changed", "deleted")


class ConsolidationReferences:
    def __init__(self, payload: dict):
        selected = [source["id"] for source in payload["sources"]]
        previous = payload["previous_summary"]
        ids = dict.fromkeys([
            *selected,
            *[source_id for key in _SOURCE_CHANGES for source_id in payload[key]],
            *_PERSISTED_POINTER.findall(previous),
        ])
        aliases = {source_id: f"S{index}" for index, source_id in enumerate(ids, start=1)}
        self._selected = {aliases[source_id]: source_id for source_id in selected}
        self.payload = {
            **payload,
            "sources": [
                {key: value for key, value in source.items() if key not in {"id", "fingerprint"}}
                | {"id": aliases[source["id"]]}
                for source in payload["sources"]
            ],
            "previous_summary": _PERSISTED_POINTER.sub(lambda match: f"memory:{aliases[match[1]]}", previous),
            **{key: [aliases[source_id] for source_id in payload[key]] for key in _SOURCE_CHANGES},
        }

    def restore(self, text: str) -> str:
        data = strict_object(text, {"memory_summary", "source_ids"}, strings=False)
        summary, ids = data["memory_summary"], data["source_ids"]
        if not isinstance(summary, str) or not isinstance(ids, list):
            raise MemoryContractError("consolidation requires string summary and list source_ids")

        def source_id(alias: object) -> str:
            if not isinstance(alias, str) or alias not in self._selected:
                raise MemoryContractError("consolidation contains an unknown or unselected source reference")
            return self._selected[alias]

        return encode({
            "memory_summary": _MODEL_POINTER.sub(lambda match: f"memory:{source_id(match[1])}", summary),
            "source_ids": [source_id(alias) for alias in ids],
        })
