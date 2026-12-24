"""Bounded visual context for one fast actor decision."""
from __future__ import annotations

import json
from typing import Any


def _collect_turn_images(
    observation: dict[str, Any] | None,
    pending_roi: tuple[str, str, str] | None,
) -> list[tuple[str, str, str]]:
    images: list[tuple[str, str, str]] = []
    if observation is not None:
        for shot in (observation.get('screenshots') or [])[:4 if 'action_sampling' in observation else 2]:
            if shot.get('historical'):
                label = f"Historical +{shot['at_ms']} ms, not valid for input. Controls: {json.dumps(shot['controls'])}"
                images.append((label, shot['mime_type'], shot['base64_image']))
                continue
            label = (
                f"Window {shot['window']['id']} ({shot['window'].get('title', '')}) "
                f"image={shot['width']}x{shot['height']} window={shot.get('window_width', shot['width'])}x"
                f"{shot.get('window_height', shot['height'])} coord_space={shot.get('coordinate_space', 'image_pixels')}"
            )
            images.append((label, shot['mime_type'], shot['base64_image']))
    if pending_roi is not None:
        images.append(pending_roi)
    return images


def _build_turn_prompt(
    *,
    goal: str,
    window_hint: str,
    steering: list[str],
    trace: list[str],
    windows: list[dict[str, Any]] | None,
    observation: dict[str, Any] | None,
    turn: int,
    max_steps: int,
) -> str:
    lines = [f'Goal: {goal}', f'Turn: {turn}/{max_steps}']
    if window_hint:
        lines.append(f'Window hint: {window_hint}')
    if steering:
        lines.append('LIVE USER STEERING (highest priority): ' + ' | '.join(steering))
    if trace:
        lines.append('Recent steps:\n' + '\n'.join(f'- {item}' for item in trace))
    if observation is not None:
        w = observation['window']
        if observation.get('reflex'):
            metrics = observation['reflex']
            summary = {key: metrics[key] for key in ('reason', 'actions', 'continuation', 'handoff_gap_ms',
                       'conflicts', 'carried', 'decision', 'decision_frame') if key in metrics}
            lines.append('Local plan (verify result visually before any further input): ' + json.dumps(summary))
        if 'input_events' in observation:
            lines.append('Shared timeline (ms; player=physical, agent=dispatched, not outcomes): ' + json.dumps(observation['input_events']))
        if 'controls' in observation:
            lines.append('Input at end of action: ' + json.dumps(observation['controls']))
        is_desktop = observation.get('capture_scope') == 'full_desktop_screen'
        if is_desktop:
            lines.append(
                f"Free Desktop Mode (full screen {observation.get('width')}x{observation.get('height')}, "
                f"native {observation.get('window_width')}x{observation.get('window_height')}, "
                f"{w.get('title', 'Desktop')!r}, settled_by={observation.get('settled_by')}): "
                "you can click anywhere on the desktop, taskbar, Start menu, or any window, and switch apps freely."
            )
            if windows:
                compact = [{'id': win['id'], 'title': win.get('title', ''), 'fg': win.get('is_foreground', False)}
                           for win in windows[:18] if win.get('title')]
                lines.append('Open windows (use select_window to restore/focus a hidden or minimized window): '
                             + json.dumps(compact, ensure_ascii=False))
        else:
            lines.append(
                f"Active window: id={w['id']} title={w.get('title', '')!r} "
                f"image={observation.get('width')}x{observation.get('height')} "
                f"window={observation.get('window_width')}x{observation.get('window_height')} "
                f"settled_by={observation.get('settled_by')}"
            )
        accessibility = observation.get('accessibility')
        tree = accessibility.get('tree') if isinstance(accessibility, dict) else None
        if isinstance(tree, str) and tree.strip():
            from src.computer_use.windows_uia import fit_accessibility_tree
            lines.append('Accessibility controls (use element_index):\n' + fit_accessibility_tree(tree, 4000))
    elif windows is not None:
        compact = [{'id': w['id'], 'title': w.get('title', ''), 'fg': w.get('is_foreground', False)}
                   for w in windows[:25] if w.get('title')]
        lines.append('Visible windows (choose select_window or launch_app): ' + json.dumps(compact, ensure_ascii=False))
    return '\n'.join(lines)


def _match_window(windows: list[dict[str, Any]], hint: str) -> dict[str, Any] | None:
    hint_clean = (hint or '').strip().lower()
    if hint_clean:
        for w in windows:
            title = str(w.get('title') or '').lower()
            app = str(w.get('app') or '').lower()
            if hint_clean in title or hint_clean in app:
                return w
        return None
    return next((w for w in windows if w.get('is_foreground') and w.get('title')), None)


def _observation_thumbnail(service, state: dict[str, Any]) -> bytes | None:
    obs_id = state.get('observation_id')
    if not obs_id:
        return None
    obs = service.observations.get(obs_id)
    return obs.thumbnail if obs is not None else None
