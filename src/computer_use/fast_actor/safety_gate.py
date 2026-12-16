"""Code-enforced destructive action gate and spatial repeat-action loop breaker."""
from __future__ import annotations

import re
from typing import Any

from ..timed_input import TIMED_ACTIONS

_SHELL_DESTRUCTIVE_TOKENS = frozenset({
    'rm', 'rmdir', 'del', 'erase', 'shred', 'unlink', 'mkfs', 'dd',
    'wipefs', 'truncate', 'chmod', 'chown', 'chgrp', 'setfacl',
    'remove-item', 'diskpart', 'icacls', 'revoke', 'grant',
})

_LABEL_DESTRUCTIVE_EN = frozenset({
    'delete', 'remove', 'trash', 'erase', 'send', 'submit',
    'purchase', 'buy', 'pay', 'checkout', 'publish', 'grant',
    'revoke', 'approve', 'uninstall', 'format',
})

_LABEL_DESTRUCTIVE_ZH = (
    '删除', '移除', '清空', '发送', '提交', '购买', '支付', '付款',
    '结账', '发布', '卸载', '格式化', '撤销权限', '授予权限',
)

_TOKEN_SPLIT = re.compile(r'[^a-z0-9-]+')
_EN_WORD_SPLIT = re.compile(r'[^a-z0-9]+')

_DESTRUCTIVE_SINGLE_KEYS = frozenset({'delete', 'del'})
_SEND_MODIFIERS = frozenset({'ctrl', 'control', 'control_l', 'control_r', 'cmd', 'meta', 'super'})
_ENTER_KEYS = frozenset({'return', 'enter'})


class SafetyConfirmationRequired(RuntimeError):
    """Raised before dispatching a code-gated destructive desktop action."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _has_destructive_shell(text: str) -> str | None:
    lowered = text.lower()
    for token in _TOKEN_SPLIT.split(lowered):
        if token in _SHELL_DESTRUCTIVE_TOKENS:
            return f'destructive command token "{token}"'
    return None


def _has_destructive_label(label: str) -> str | None:
    lowered = label.lower()
    for token in _EN_WORD_SPLIT.split(lowered):
        if token in _LABEL_DESTRUCTIVE_EN:
            return f'destructive control label "{token}"'
    for zh in _LABEL_DESTRUCTIVE_ZH:
        if zh in label:
            return f'destructive control label "{zh}"'
    return None


def _destructive_chord(chord: str) -> str | None:
    parts = [p.strip().lower() for p in re.split(r'[+\s]+', chord) if p.strip()]
    if not parts:
        return None
    if any(part in _DESTRUCTIVE_SINGLE_KEYS for part in parts):
        return f'destructive key chord "{chord}"'
    has_mod = any(part in _SEND_MODIFIERS for part in parts)
    if has_mod and any(part in _ENTER_KEYS for part in parts):
        return f'submit/send key chord "{chord}"'
    if 'alt' in parts or 'alt_l' in parts or 'alt_r' in parts:
        if 'f4' in parts:
            return f'window close key chord "{chord}"'
    return None


def classify_step_risk(
    step: dict[str, Any],
    *,
    elements: list[dict[str, Any]] | None = None,
) -> str | None:
    """Return a human-readable confirmation reason if `step` is potentially destructive."""
    action = step.get('action')
    if action in TIMED_ACTIONS or action == 'wait':
        return None

    if action == 'press_key':
        key = str(step.get('key') or '').strip()
        hit = _destructive_chord(key)
        if hit:
            return f'Requires user confirmation before {hit}.'

    if action == 'type_text':
        text = str(step.get('text') or '')
        hit = _has_destructive_shell(text)
        if hit:
            return f'Requires user confirmation before typing text containing {hit}.'

    if action == 'set_value':
        value = str(step.get('value') or '')
        hit = _has_destructive_shell(value)
        if hit:
            return f'Requires user confirmation before setting value containing {hit}.'

    idx = step.get('element_index')
    if isinstance(idx, int) and elements and 0 <= idx < len(elements):
        name = str(elements[idx].get('name') or '').strip()
        if name:
            hit = _has_destructive_label(name)
            if hit:
                return f'Requires user confirmation before {action} on "{name[:60]}" ({hit}).'
    return None


def classify_steps_risk(
    steps: list[dict[str, Any]] | None,
    *,
    elements: list[dict[str, Any]] | None = None,
) -> str | None:
    if not steps:
        return None
    for step in steps:
        if isinstance(step, dict):
            reason = classify_step_risk(step, elements=elements)
            if reason is not None:
                return reason
    return None


class RepeatActionGuard:
    """Break stuck loops where identical or same-spot clicks repeat despite animated pixels."""

    def __init__(self, *, limit: int = 4, click_tolerance_ratio: float = 0.01) -> None:
        self.limit = max(2, int(limit))
        self.click_tolerance_ratio = float(click_tolerance_ratio)
        self._last_sig: tuple[Any, ...] | None = None
        self._streak = 0

    def reset(self) -> None:
        self._last_sig = None
        self._streak = 0

    def observe(self, steps: list[dict[str, Any]] | None, image_size: tuple[int, int] | None) -> bool:
        """Record one dispatched batch; return True once `limit` consecutive identical batches occur."""
        if not steps:
            self.reset()
            return False
        sig = tuple(self._normalize_step(step, image_size) for step in steps if isinstance(step, dict))
        if not sig:
            self.reset()
            return False
        if self._last_sig is not None and self._matches(self._last_sig, sig):
            self._streak += 1
        else:
            self._last_sig = sig
            self._streak = 1
        return self._streak >= self.limit

    @staticmethod
    def _normalize_step(step: dict[str, Any], image_size: tuple[int, int] | None) -> tuple[Any, ...]:
        action = step.get('action')
        if action == 'click' and step.get('element_index') is None and step.get('x') is not None and step.get('y') is not None:
            w, h = image_size if image_size and image_size[0] > 0 and image_size[1] > 0 else (1000, 1000)
            return (
                'click_pt',
                step.get('mouse_button', 'left'),
                step.get('click_count', 1),
                float(step['x']) / w,
                float(step['y']) / h,
            )
        return (action, tuple(sorted((k, repr(v)) for k, v in step.items() if k != 'action')))

    def _matches(self, prev: tuple[Any, ...], curr: tuple[Any, ...]) -> bool:
        if len(prev) != len(curr):
            return False
        tol = self.click_tolerance_ratio + 1e-9
        for a, b in zip(prev, curr):
            if a[0] == 'click_pt' and b[0] == 'click_pt':
                if a[1] != b[1] or a[2] != b[2]:
                    return False
                if abs(a[3] - b[3]) > tol or abs(a[4] - b[4]) > tol:
                    return False
            elif a != b:
                return False
        return True
