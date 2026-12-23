"""Strict identity and bounded in-round/handoff memory for observed limitations."""
from __future__ import annotations

from typing import TypeVar


PREREQUISITE_LIMIT = 12
LimitationKey = tuple[str, str]
_T = TypeVar('_T')


def limitation_identity(place: str, limitation: str) -> LimitationKey | None:
    """Strict identity key: outer-stripped place + outer-stripped limitation.

    Preserves case, internal text, identifiers, and punctuation; never merges paraphrases.
    """
    clean_limitation = limitation.strip()
    if not clean_limitation:
        return None
    return (place.strip(), clean_limitation)


def _trim_oldest(mapping: dict[LimitationKey, _T], maxlen: int) -> None:
    while len(mapping) > maxlen:
        mapping.pop(next(iter(mapping)))


class LimitationMemory:
    """Bounded per-scope limitation tracker separating live reminders from cross-round handoff."""

    def __init__(self, maxlen: int = PREREQUISITE_LIMIT):
        if maxlen < 1:
            raise ValueError('LimitationMemory maxlen must be positive.')
        self.maxlen = maxlen
        self.live: dict[LimitationKey, dict] = {}
        self.handoff: dict[LimitationKey, dict] = {}

    def record(self, *, view: int, place: str, limitation: str, evidence: str) -> str:
        """Record one observed limitation with its original place and evidence; return stripped text."""
        key = limitation_identity(place, limitation)
        if key is None:
            return ''
        clean_place, clean_limitation = key
        self.live.pop(key, None)
        self.live[key] = dict(view=view, place=clean_place, message=clean_limitation)
        _trim_oldest(self.live, self.maxlen)

        prior = self.handoff.pop(key, None)
        kept_evidence = (
            prior['evidence']
            if prior is not None and not evidence.strip() and prior['evidence'].strip()
            else evidence
        )
        self.handoff[key] = dict(
            view=view,
            place=clean_place,
            limitation=clean_limitation,
            evidence=kept_evidence,
        )
        _trim_oldest(self.handoff, self.maxlen)
        return clean_limitation

    def clear_live(self) -> None:
        """Clear live reminders on verified objective_changed without discarding scope handoff."""
        self.live.clear()

    def clear(self) -> None:
        """Clear both live and cross-round handoff state on scope change."""
        self.live.clear()
        self.handoff.clear()

    def handoff_entries(self) -> list[dict]:
        """Return shallow copies of bounded distinct handoff entries in recency order."""
        return [dict(item) for item in self.handoff.values()]
