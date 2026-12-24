"""Resolve and validate the authorized viewport before creating a live operator."""
from __future__ import annotations

from typing import Literal

from ..contracts import ComputerUseError
from ..realtime.action_space import LIVE_ALL_CONTROLS, LiveControl, TrackerConfig
from ..realtime.policy import Box
from .gameplay import Gameplay, select_live_area, select_static_anchor
from .prompt import _match_window


def resolve_gameplay(
    *,
    service,
    owner: str,
    cancel,
    window_hint: str,
    gameplay: dict | None,
    controls: Literal['all'] | list[LiveControl] | None,
    observation_id: str | None,
    area: dict | None,
    anchor: dict | None,
    status_region: dict | None,
    tracker: TrackerConfig | None = None,
) -> tuple[Gameplay | None, str]:
    """Resolve an explicit or one-step live gameplay scope. Returns (scope, remaining_window_hint)."""
    if gameplay is not None and controls is not None:
        raise ComputerUseError('Supply either controls or gameplay, not both.')
    if gameplay is None and controls is None:
        return None, window_hint

    if controls == 'all':
        controls = list(LIVE_ALL_CONTROLS)
    elif controls is not None and not isinstance(controls, list):
        raise ComputerUseError('Live controls must be "all" or a list of game controls.')
    raw = dict(gameplay) if gameplay is not None else {
        'observation_id': observation_id,
        'area': area,
        'anchor': anchor,
        'controls': controls,
        'continuous': True,
        'status_region': status_region,
    }
    if raw.get('observation_id') and gameplay is None:
        # The top-level controls shortcut tolerates stale/non-foreground observation_id or co-passed window_hint
        # by gracefully refreshing the target window instead of aborting on startup.
        try:
            service.actor_reference(owner, raw, cancel)
            window_hint = ''
        except ComputerUseError:
            raw['observation_id'] = None

    if not raw.get('observation_id'):
        windows = service.call('list_windows', owner, {}, cancel)['windows']
        target = _match_window(windows, window_hint)
        if target is None:
            raise ComputerUseError(
                f'No visible window matched {window_hint!r}.' if window_hint else 'No foreground target window found.'
            )
        activated = False
        if not target.get('is_foreground'):
            service.call('activate_window', owner, {'window': target}, cancel)
            target = dict(target, is_foreground=True)
            activated = True
        state = service.call(
            'get_window_state',
            owner,
            {
                'window': target,
                'include_screenshot': True,
                'capture_mode': 'window',
                'include_related': False,
                'settle_mode': 'fixed' if activated else 'none',
                'settle_ms': 80 if activated else 0,
                'image_profile': 'fast',
            },
            cancel,
        )
        raw['observation_id'] = state['observation_id']
        window_hint = ''
    elif window_hint:
        raise ComputerUseError('Use the exact gameplay observation_id without window_hint.')

    _, ref = service.actor_reference(owner, raw, cancel)
    if raw.get('area') is None:
        raw['area'] = select_live_area(ref).model_dump()
    # Live continuous mode uses HWND-locked WGC + 125Hz native focus/bounds verification when anchor is omitted,
    # avoiding brittle guesses on fullscreen 3D scenes where top pixels are moving sky/walls.
    if raw.get('anchor') is None and raw.get('continuous') is False:
        area_box = Box.model_validate(raw['area'])
        raw['anchor'] = select_static_anchor(ref, area_box).model_dump()
    if tracker is not None:
        raw['tracker'] = tracker
    return Gameplay.model_validate(raw), window_hint
