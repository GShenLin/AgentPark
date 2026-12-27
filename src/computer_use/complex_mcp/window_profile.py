"""Per-window persistent semantic profile (controls, validated HUD ROIs, and durable app notes)."""
from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any

from .window_lease import default_lease_dir

_SAFE_KEY_RE = re.compile(r'[^a-zA-Z0-9._-]+')
_MAX_ROIS = 6
_MAX_NOTES = 6
_MAX_CONTROLS = 16


class WindowProfileStore:
    """Stores stable per-application semantics on disk and renders a cache-friendly prompt prefix."""

    def __init__(self, window_key: str, *, store_dir: Path | None = None) -> None:
        self._window_key = str(window_key or '').strip()
        self._dir = store_dir or default_lease_dir()
        safe = _SAFE_KEY_RE.sub('_', self._window_key or 'default').strip('_') or 'default'
        self._path = self._dir / f'profile-{safe}.json'
        self.controls_map: dict[str, str] = {}
        self.hud_rois: dict[str, dict[str, int]] = {}
        self.notes: list[str] = []
        self._load()

    def _load(self) -> None:
        if not self._window_key:
            return
        try:
            data = json.loads(self._path.read_text(encoding='utf-8'))
        except (FileNotFoundError, OSError, json.JSONDecodeError):
            return
        if not isinstance(data, dict):
            return
        raw_controls = data.get('controls_map')
        if isinstance(raw_controls, dict):
            self.controls_map = {
                str(k).strip()[:32]: str(v).strip()[:32]
                for k, v in list(raw_controls.items())[:_MAX_CONTROLS]
                if str(k).strip() and str(v).strip()
            }
        raw_rois = data.get('hud_rois')
        if isinstance(raw_rois, dict):
            for name, box in list(raw_rois.items())[:_MAX_ROIS]:
                parsed = self._sanitize_box(box)
                if parsed is not None and str(name).strip():
                    self.hud_rois[str(name).strip()[:32]] = parsed
        raw_notes = data.get('notes')
        if isinstance(raw_notes, list):
            self.notes = [str(n).strip()[:240] for n in raw_notes if str(n).strip()][:_MAX_NOTES]

    def _save(self) -> None:
        if not self._window_key:
            return
        try:
            self._dir.mkdir(parents=True, exist_ok=True)
            payload = {
                'window_key': self._window_key,
                'controls_map': self.controls_map,
                'hud_rois': self.hud_rois,
                'notes': self.notes,
            }
            self._path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8')
        except OSError:
            pass

    @staticmethod
    def _sanitize_box(raw: Any) -> dict[str, int] | None:
        if hasattr(raw, 'x') and hasattr(raw, 'y') and hasattr(raw, 'width') and hasattr(raw, 'height'):
            raw = {'x': raw.x, 'y': raw.y, 'width': raw.width, 'height': raw.height}
        if not isinstance(raw, dict):
            return None
        try:
            x, y = int(raw['x']), int(raw['y'])
            w, h = int(raw['width']), int(raw['height'])
        except (KeyError, TypeError, ValueError):
            return None
        if x < 0 or y < 0 or w < 1 or h < 1:
            return None
        return {'x': x, 'y': y, 'width': w, 'height': h}

    def update_hud_rois(self, probe_rois: dict[str, Any] | None, *, valid_names: set[str] | None = None) -> bool:
        """Persist confirmed HUD bar ROIs (only updating entries verified as real HUD bars when valid_names given)."""
        if not probe_rois:
            return False
        changed = False
        for name, box in probe_rois.items():
            key = str(name).strip()[:32]
            if not key:
                continue
            if valid_names is not None and key not in valid_names:
                continue
            parsed = self._sanitize_box(box)
            if parsed is None:
                continue
            if self.hud_rois.get(key) != parsed and (key in self.hud_rois or len(self.hud_rois) < _MAX_ROIS):
                self.hud_rois[key] = parsed
                changed = True
        if changed:
            self._save()
        return changed

    def merge_profile(
        self,
        *,
        controls_map: dict[str, str] | None = None,
        hud_rois: dict[str, Any] | None = None,
        notes: list[str] | None = None,
    ) -> bool:
        """Explicitly merge stable window controls, HUD ROIs, or notes and persist to disk."""
        changed = False
        if controls_map:
            for k, v in controls_map.items():
                ks, vs = str(k).strip()[:32], str(v).strip()[:32]
                if ks and vs and self.controls_map.get(ks) != vs and len(self.controls_map) < _MAX_CONTROLS:
                    self.controls_map[ks] = vs
                    changed = True
        if hud_rois:
            changed = self.update_hud_rois(hud_rois) or changed
        if notes:
            for note in notes:
                ns = str(note).strip()[:240]
                if ns and ns not in self.notes:
                    self.notes = (self.notes + [ns])[-_MAX_NOTES:]
                    changed = True
        if changed:
            self._save()
        return changed

    def format_prompt_block(self) -> str:
        """Render deterministic, cache-stable profile summary for the Coach prompt prefix."""
        parts: list[str] = []
        if self.controls_map:
            pairs = ', '.join(f'{k}={self.controls_map[k]}' for k in sorted(self.controls_map))
            parts.append(f'  Controls: {pairs}')
        if self.hud_rois:
            rois_json = json.dumps(dict(sorted(self.hud_rois.items())), ensure_ascii=False)
            parts.append(f'  Verified HUD ROIs: {rois_json}')
        if self.notes:
            for note in self.notes:
                parts.append(f'  Rule: {note}')
        if not parts:
            return ''
        return f'Persistent window profile ({self._window_key}):\n' + '\n'.join(parts)
