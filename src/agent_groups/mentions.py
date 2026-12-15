"""Deterministic @mention resolution for group messages."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import Sequence

BROADCAST_TOKENS = ("everyone", "所有人", "全员")
_LEADING_BLOCKED = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_./%+@＠\\-")


@dataclass(frozen=True)
class MentionResolution:
    broadcast: bool = False
    recipient_ids: tuple[str, ...] = ()

    @property
    def has_mentions(self) -> bool:
        return self.broadcast or bool(self.recipient_ids)


def _is_leading_boundary(text: str, index: int) -> bool:
    return index == 0 or text[index - 1] not in _LEADING_BLOCKED


def _is_trailing_boundary(text: str, end: int) -> bool:
    if end >= len(text):
        return True
    ch = text[end]
    return not (ch.isalnum() or ch in ("_", "-"))


def _build_candidates(
    members: Sequence[tuple[str, str | None]],
) -> list[tuple[str, str | None, bool]]:
    """Return sorted (token, node_id_or_None_for_broadcast, case_insensitive) entries."""
    member_entries: list[tuple[str, str]] = []
    node_ids_lower = {node_id.casefold() for node_id, _ in members}
    label_owners: dict[str, set[str]] = defaultdict(set)
    for node_id, display_name in members:
        label_owners[node_id.casefold()].add(node_id)
        cleaned = (display_name or "").strip()
        if cleaned and cleaned != node_id:
            label_owners[cleaned.casefold()].add(node_id)

    for node_id, display_name in members:
        member_entries.append((node_id, node_id))
        cleaned = (display_name or "").strip()
        if cleaned and cleaned != node_id:
            lowered = cleaned.casefold()
            if lowered not in node_ids_lower and label_owners[lowered] == {node_id}:
                member_entries.append((cleaned, node_id))

    exact_map: dict[str, str] = {}
    for token, node_id in member_entries:
        exact_map.setdefault(token, node_id)

    ci_owners: dict[str, set[str]] = defaultdict(set)
    for token, node_id in member_entries:
        ci_owners[token.casefold()].add(node_id)

    candidates: list[tuple[str, str | None, bool]] = []
    for token, node_id in exact_map.items():
        candidates.append((token, node_id, False))
    for lowered, owners in ci_owners.items():
        if len(owners) == 1:
            node_id = next(iter(owners))
            candidates.append((lowered, node_id, True))

    occupied_lower = set(ci_owners.keys())
    for broadcast_token in BROADCAST_TOKENS:
        if broadcast_token.casefold() not in occupied_lower:
            candidates.append((broadcast_token.casefold(), None, True))

    # Longest match first; exact match before case-insensitive; member before broadcast.
    candidates.sort(key=lambda item: (-len(item[0]), 1 if item[2] else 0, 1 if item[1] is None else 0))
    return candidates


def resolve_group_mentions(
    text: str,
    members: Sequence[tuple[str, str | None]],
) -> MentionResolution:
    """Extract explicit @member and @everyone targets from message text.

    Plain text names without a leading @/＠ are never treated as mentions.
    Unrecognized @tokens (e.g. code decorators or email addresses) are ignored.
    """
    if not text or ("@" not in text and "＠" not in text):
        return MentionResolution()
    candidates = _build_candidates(members)
    if not candidates:
        return MentionResolution()

    broadcast = False
    recipient_ids: list[str] = []
    seen: set[str] = set()
    index = 0
    length = len(text)
    while index < length:
        ch = text[index]
        if ch in ("@", "＠") and _is_leading_boundary(text, index):
            start = index + 1
            matched_end: int | None = None
            for token, node_id, case_insensitive in candidates:
                end = start + len(token)
                if end > length or not _is_trailing_boundary(text, end):
                    continue
                segment = text[start:end]
                matched = (segment.casefold() == token) if case_insensitive else (segment == token)
                if not matched:
                    continue
                if node_id is None:
                    broadcast = True
                elif node_id not in seen:
                    seen.add(node_id)
                    recipient_ids.append(node_id)
                matched_end = end
                break
            if matched_end is not None:
                index = matched_end
                continue
        index += 1

    if broadcast:
        return MentionResolution(broadcast=True, recipient_ids=())
    return MentionResolution(broadcast=False, recipient_ids=tuple(recipient_ids))
