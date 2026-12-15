"""Bounded multi-window snapshots, smart frame-diff settling, and exact input credentials."""
from __future__ import annotations

import uuid

from src.runtime_cancellation import raise_if_cancel_requested, sleep_with_cancel
from .action_overlay import annotate_action
from .contracts import ComputerUseError, Observation, integer
from .frame_diff import (
    IMAGE_PROFILES,
    SETTLE_MODES,
    downscale_luma,
    encode_prepared_image,
    prepare_display_image,
    smart_settle_capture,
)


MAX_SCREENSHOTS = 4


def observation_options(args):
    options = {key: args.get(key, default) for key, default in (
        ('include_text', False),
        ('include_screenshot', True),
        ('include_related', True),
        ('capture_mode', 'window'),
        ('max_elements', 200),
        ('settle_ms', 200),
        ('settle_mode', 'smart'),
        ('image_profile', 'fast'),
    )}
    for key in ('include_text', 'include_screenshot'):
        if not isinstance(options[key], bool):
            raise ComputerUseError(f'{key} must be a boolean')
    if not isinstance(options['include_related'], bool) and options['include_related'] != 'new_only':
        raise ComputerUseError('include_related must be a boolean or "new_only"')
    if not options['include_text'] and not options['include_screenshot']:
        raise ComputerUseError('Request a screenshot, accessibility text, or both.')
    if options['capture_mode'] not in ('window', 'visible_region'):
        raise ComputerUseError('capture_mode must be window or visible_region')
    if options['settle_mode'] not in SETTLE_MODES:
        raise ComputerUseError(f'settle_mode must be one of {list(SETTLE_MODES)}')
    if options['image_profile'] not in IMAGE_PROFILES:
        raise ComputerUseError(f'image_profile must be one of {sorted(IMAGE_PROFILES)}')
    integer(options['max_elements'], 'max_elements', 1, 500)
    integer(options['settle_ms'], 'settle_ms', 0, 3000)
    return options


def collect_observations(
    backend,
    owner,
    window,
    options,
    cancel,
    *,
    clock,
    generation,
    ttl,
    pointer_feedback=None,
    pre_thumbnail: bytes | None = None,
    previous_transient_ids: tuple[int, ...] = (),
):
    settle_mode = options['settle_mode']
    settle_ms = options['settle_ms']
    image_profile = options['image_profile']
    settled_by = 'none'
    settled_elapsed_ms = 0
    prefetched_primary_image = None

    if settle_mode == 'fixed' and settle_ms > 0:
        sleep_with_cancel(settle_ms / 1000, cancel)
        settled_by = 'fixed_delay'
        settled_elapsed_ms = settle_ms
    elif settle_mode == 'smart' and settle_ms > 0 and options['include_screenshot'] and pre_thumbnail is not None:
        prefetched_primary_image, settled_by, settled_elapsed_ms = smart_settle_capture(
            lambda: backend.capture(window, cancel, options['capture_mode']),
            cancel,
            pre_thumbnail=pre_thumbnail,
            max_settle_ms=settle_ms,
            clock=clock,
        )
    elif settle_mode == 'smart' and settle_ms > 0 and pre_thumbnail is not None:
        sleep_with_cancel(min(settle_ms, 100) / 1000, cancel)
        settled_by = 'fixed_delay'
        settled_elapsed_ms = min(settle_ms, 100)

    observations = {}
    screenshots = []

    def capture(target, mode, pre_image=None):
        rect = backend.rectangle(target)
        state = backend.observe(target, options['include_text'], options['max_elements'], cancel)
        if not options['include_screenshot']:
            raw_image = None
        elif pre_image is not None and pre_image.size == (rect[2] - rect[0], rect[3] - rect[1]):
            raw_image = pre_image
        else:
            raw_image = backend.capture(target, cancel, mode)
        raise_if_cancel_requested(cancel)
        current = backend.resolve(target)
        if rect != backend.rectangle(current):
            raise ComputerUseError('Window changed during observation; observe again.')
        token = uuid.uuid4().hex
        win_w = rect[2] - rect[0]
        win_h = rect[3] - rect[1]
        view = {
            'window': current,
            'observation_id': token,
            'screenshotId': token if raw_image is not None else None,
            'bounds': dict(zip(('left', 'top', 'right', 'bottom'), rect)),
            'window_width': win_w,
            'window_height': win_h,
            'coordinate_space': 'window_pixels',
            'accessibility': state.get('accessibility'),
            'native_focus': state.get('native_focus'),
            'expires_in_seconds': ttl,
            'capture_scope': 'selected_window_only' if mode == 'window' else 'visible_screen_region',
            'image_profile': image_profile,
        }
        img_w = 0
        img_h = 0
        thumb = None
        if raw_image is not None:
            if raw_image.size != (win_w, win_h):
                raise ComputerUseError(f'Capture size {raw_image.size} does not match window bounds; observe again.')
            thumb = downscale_luma(raw_image)
            prepared, _ = prepare_display_image(raw_image, image_profile)
            img_w, img_h = prepared.size
            if (img_w, img_h) != (win_w, win_h):
                view['coordinate_space'] = 'image_pixels'
            overlay = None
            if pointer_feedback is not None:
                prepared, overlay = annotate_action(prepared, rect, pointer_feedback)
            mime_type, encoded = encode_prepared_image(prepared, image_profile)
            view.update(width=img_w, height=img_h, mime_type=mime_type)
            screenshots.append({key: view[key] for key in (
                'window', 'observation_id', 'screenshotId', 'bounds', 'window_width', 'window_height',
                'coordinate_space', 'capture_scope', 'image_profile', 'width', 'height', 'mime_type',
            )})
            screenshots[-1].update({
                'id': token,
                'image_order': len(screenshots) - 1,
                'z_index': state.get('z_order', {}).get(target['id']),
                'base64_image': encoded,
            })
            if overlay is not None:
                screenshots[-1]['action_overlay'] = overlay
        transient_ids = tuple(w['id'] for w in state.get('transient_windows', []))
        observations[token] = Observation(
            owner, current, rect, state.get('elements', []), state.get('focus'),
            clock(), generation, raw_image is not None, state.get('native_focus'),
            window, options.copy(), image_width=img_w, image_height=img_h,
            thumbnail=thumb, transient_ids=transient_ids,
        )
        return view, state

    primary, state = capture(window, options['capture_mode'], prefetched_primary_image)
    related = state.get('related_windows', [])
    transients = state.get('transient_windows', [])
    include_related = options['include_related']
    if include_related is False:
        candidates = []
    elif include_related == 'new_only':
        prior = set(previous_transient_ids)
        candidates = [w for w in transients if w['id'] not in prior]
    else:
        candidates = transients
    selected = candidates[:MAX_SCREENSHOTS - 1]
    related_states = []
    for target in selected:
        raise_if_cancel_requested(cancel)
        mode = 'visible_region' if target.get('is_tool_window') else options['capture_mode']
        try:
            view, _ = capture(target, mode)
            related_states.append(view)
        except ComputerUseError as exc:
            related_states.append({'window': target, 'observation_error': str(exc)})
    for observation in observations.values():
        current = backend.resolve(observation.window)
        if backend.rectangle(current) != observation.rect:
            raise ComputerUseError('A captured window changed during the snapshot; observe again.')
    result = {
        **primary,
        'kind': 'computer_use_state',
        'screenshots': screenshots,
        'related_windows': related,
        'related_states': related_states,
        'omitted_window_ids': [w['id'] for w in candidates[len(selected):]],
        'settle_ms': settle_ms,
        'settle_mode': settle_mode,
        'settled_by': settled_by,
        'settled_elapsed_ms': settled_elapsed_ms,
        'render_complete_verified': False,
        'next': (
            'Inspect the returned images/state before choosing the next action or act_sequence. '
            'Use that window\'s observation_id and coordinates relative to that image '
            '(or use inspect_region for 1:1 native-pixel zoom on dense UI).'
        ),
    }
    return result, observations
