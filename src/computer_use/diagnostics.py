"""Read-only environment readiness diagnostics for Windows Computer Use."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from src.config_loader import ConfigLoader
from .fast_actor.contracts import DEFAULT_FAST_PROVIDER

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def diagnose_desktop_environment(*, provider_id: str = DEFAULT_FAST_PROVIDER) -> dict[str, Any]:
    """Return structured local readiness checks (never exposing credential values)."""
    checks: dict[str, Any] = {
        'platform': os.name,
        'windows_supported': os.name == 'nt',
    }
    hud_exe = PROJECT_ROOT / 'desktop/node-window/node_modules/electron/dist/electron.exe'
    hud_script = PROJECT_ROOT / 'desktop/screen-annotations/main.cjs'
    checks['hud_overlay'] = {
        'ready': bool(os.name == 'nt' and hud_exe.is_file() and hud_script.is_file()),
        'electron_present': hud_exe.is_file(),
        'script_present': hud_script.is_file(),
    }
    try:
        import cv2  # noqa: F401
        import numpy  # noqa: F401
        checks['local_vision'] = {'ready': True}
    except Exception as exc:
        checks['local_vision'] = {'ready': False, 'error': type(exc).__name__}

    if os.name == 'nt':
        try:
            from .windows_session import require_input_desktop
            require_input_desktop()
            checks['input_desktop'] = {'ready': True}
        except Exception as exc:
            checks['input_desktop'] = {'ready': False, 'error': str(exc)}
    else:
        checks['input_desktop'] = {'ready': False, 'error': 'Windows only'}

    try:
        cfg = ConfigLoader().get_provider_config(provider_id)
        if isinstance(cfg, dict):
            checks['vision_provider'] = {
                'ready': True,
                'provider_id': provider_id,
                'type': str(cfg.get('type') or cfg.get('provider') or ''),
                'auth_mode': str(cfg.get('authMode') or 'api_key'),
                'websocket_enabled': cfg.get('responsesWebSocket') is True,
            }
        else:
            checks['vision_provider'] = {'ready': False, 'provider_id': provider_id, 'error': 'Not configured'}
    except Exception as exc:
        checks['vision_provider'] = {'ready': False, 'provider_id': provider_id, 'error': str(exc)}

    checks['ready'] = all(
        bool(checks[k].get('ready')) for k in ('hud_overlay', 'local_vision', 'input_desktop', 'vision_provider')
    )
    return checks
