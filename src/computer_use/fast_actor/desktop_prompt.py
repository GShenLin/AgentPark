"""Prompt formatting and image collection helpers for the desktop UI execution loop."""
from __future__ import annotations

import base64
import json
from typing import Any


def match_window(windows: list[dict[str, Any]], hint: str) -> dict[str, Any] | None:
    if not hint:
        return None
    needle = hint.strip().lower()
    for win in windows:
        if needle in str(win.get('title') or '').lower() or needle in str(win.get('app') or '').lower():
            return win
    return None


def obs_elements(obs: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not obs:
        return []
    acc = obs.get('accessibility')
    if isinstance(acc, dict) and isinstance(acc.get('elements'), list):
        return acc['elements']
    if isinstance(obs.get('elements'), list):
        return obs['elements']
    return []


def collect_images(obs: dict[str, Any], roi: dict[str, Any] | None = None) -> list[tuple[str, str, str]]:
    images: list[tuple[str, str, str]] = []
    for idx, shot in enumerate(obs.get('screenshots') or ()):
        data = shot.get('data') or shot.get('base64_image')
        if not data:
            continue
        prefix = 'Historical ' if shot.get('historical') else ''
        label = f'{prefix}screenshot[{idx}] {shot.get("width", 0)}x{shot.get("height", 0)}'
        images.append((label, str(shot.get('mime_type') or 'image/jpeg'), str(data)))
    if roi:
        if isinstance(roi.get('roi'), dict):
            roi_shots = [roi['roi']]
        elif isinstance(roi.get('screenshots'), list):
            roi_shots = roi['screenshots']
        else:
            roi_shots = [roi]
        for shot in roi_shots:
            data = shot.get('data') or shot.get('base64_image')
            if data:
                images.append((
                    f'inspect_region ({shot.get("x", 0)},{shot.get("y", 0)} {shot.get("width", 0)}x{shot.get("height", 0)})',
                    str(shot.get('mime_type') or 'image/png'),
                    str(data),
                ))
    return images


def thumbnail_bytes(obs: dict[str, Any]) -> bytes | None:
    shots = obs.get('screenshots') or ()
    if not shots:
        return None
    raw = shots[0].get('data') or shots[0].get('base64_image')
    if not raw:
        return None
    try:
        return base64.b64decode(raw)
    except Exception:
        return None


def image_size(obs: dict[str, Any]) -> tuple[int, int] | None:
    shots = obs.get('screenshots') or ()
    if not shots:
        return None
    w, h = shots[0].get('width'), shots[0].get('height')
    return (int(w), int(h)) if w and h else None


def build_desktop_prompt(
    *,
    goal: str,
    steering: list[str],
    windows: list[dict[str, Any]],
    obs: dict[str, Any],
    trace: list[str],
    turn: int,
    max_steps: int,
) -> str:
    elements = obs_elements(obs)
    compact_els = [
        {k: el[k] for k in ('index', 'role', 'name', 'value', 'rect') if k in el and el[k] not in ('', None)}
        for el in elements[:60]
    ]
    compact_wins = [
        {'index': i, 'title': w.get('title', ''), 'app': w.get('app', ''), 'fg': bool(w.get('is_foreground'))}
        for i, w in enumerate(windows[:12])
    ]
    lines = [f'Goal: {goal}', f'Turn: {turn}/{max_steps}']
    if steering:
        lines.append('User steering: ' + ' ; '.join(steering[-4:]))
    if trace:
        lines.append('Recent actions: ' + ' | '.join(trace[-5:]))
    if compact_wins:
        lines.append('Windows: ' + json.dumps(compact_wins, ensure_ascii=False))
    if compact_els:
        lines.append('Accessibility elements: ' + json.dumps(compact_els, ensure_ascii=False))
    return '\n'.join(lines)
