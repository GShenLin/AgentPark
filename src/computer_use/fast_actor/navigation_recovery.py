"""Session-local evidence of recurring blocked views and the approach to them."""
from __future__ import annotations

from collections import Counter, deque
from dataclasses import dataclass

import numpy as np

from ..realtime.camera_motion import resolve_camera_intent
from ..realtime.combat_observation import explicit_combat_intent
from ..realtime.scene_expansion import matches_view
from .progress import Image


@dataclass(frozen=True, eq=False)
class StopView:
    policy: int
    frame: int
    keys: tuple[str, ...]
    gray: np.ndarray


class NavigationRecovery:
    """Compare stop endpoints directly. Never infer world coordinates from yaw or brightness."""

    def __init__(self):
        self.stops: deque[StopView] = deque(maxlen=24)
        self.approach: deque[tuple[int, np.ndarray, Image]] = deque(maxlen=3)
        self.inspected: deque[np.ndarray] = deque(maxlen=8)
        self.clear_moves = 0
        self.retries = ()
        self.guidance = ''
        self.reference: Image | None = None

    def reset(self):
        self.stops.clear()
        self.approach.clear()
        self.inspected.clear()
        self.clear_moves = 0
        self.retries = ()
        self.guidance = ''
        self.reference = None

    def _show_approach(self, gray):
        for seq, old, shot in reversed(self.approach):
            if not matches_view(old, gray):
                self.reference = (f'Approach frame {seq} (historical, before stops, route unverified)',
                                  shot[1], shot[2])
                break

    def observe(self, row, gray, image, *, combat, state):
        self.retries = ()
        self.guidance = ''
        self.reference = None
        events = row['stillness']
        travel_stopped = state.get('travel') == 'stopped_on_stillness'
        if (combat or gray is None or not np.ptp(gray) or row['player_assisted']
                or row['withheld'] or row['interrupted'] or state.get('gauge_triggered')
                or (state.get('tracking') and not travel_stopped and state.get('travel') != 'requested')
                or state.get('watch_triggered') or state.get('interval_blocked_controls')
                or any(e.get('yielded') for e in events + row['stillness_reflex'])):
            self.reset()
            return
        if row['active_stillness_reflex'] or state.get('active_reaction'):
            return
        frame = row['to_frame']
        # A detour and a second stop can share a policy. A single endpoint
        # cannot be assigned to two policies whose events arrived together.
        event = events[-1] if events else None
        if event:
            self.clear_moves = 0
            # A stop followed by a camera response belongs to the old
            # heading. Never label the newly revealed direction as blocked.
            if event.get('stillness_yaw'):
                if event.get('inspection'):
                    if self.stops:
                        self.inspected.append(self.stops[-1].gray)
                    self.guidance = (
                        'A side inspection was requested at the last stop. Check actual camera '
                        'motion. Compare the ground on this side with the previous blocked view. '
                        'Camera rotation alone gives no evidence of passage.'
                    )
                return
            keys = tuple(sorted(event['keys']))
            if (event['policy'] is None or not keys or event.get('no_reported_actor_input')
                    or event['state'] not in ('stopped', 'skipped_unchanged_hold', 'finished')
                    or not set(keys).issubset(row['controls'])):
                return
            if self.stops and self.stops[-1].policy > event['policy']:
                return
            if self.stops and self.stops[-1].policy == event['policy']:
                self.stops.pop()
            self.stops.append(StopView(event['policy'], frame, keys, gray))
        elif not self.stops:
            if row['move_ms'] and not row['same_background']:
                self.approach.append((frame, gray, image))
            return
        matches = [s for s in self.stops if matches_view(s.gray, gray)]
        if matches:
            self.clear_moves = 0
        elif (not events and not row['stillness_reflex'] and not row['same_background']
              and not row['dx'] and not row['dy'] and row['move_ms']):
            # Retire old references only after movement away from the known
            # views. A camera-only scan must not erase the way back.
            self.clear_moves += 1
            if self.clear_moves >= 2:
                self.reset()
                self.approach.append((frame, gray, image))
            return
        if len(matches) < 2:
            if (travel_stopped and event and event['state'] == 'stopped'
                    and not row['stillness_reflex'] and not state.get('held')):
                self.guidance = (
                    f'Travel stopped at frame {frame} using {list(keys)}. Check for a menu first. '
                    'In the world, check the nearest obstacle at foot level before aiming farther away. '
                    'If pressed against it, regain clearance on known ground with a bounded reverse '
                    'or sideways move alone. Verify separation before turning toward an opening. '
                    'An opening behind the obstacle does not establish a connected path.'
                )
                self._show_approach(gray)
            return
        counts = Counter(s.keys for s in matches)
        evidence = ', '.join(f'{"+".join(k)} x{n}' for k, n in counts.most_common(5))
        self.guidance = (
            f'Navigation loop. Background matches stops from {len(matches)} distinct policies '
            f'(earliest review frame {matches[0].frame}). Stopped holds: {evidence}. '
            'Treat prior route suggestions and apparent openings as unverified. Check the ground '
            'from the feet past the nearest barrier. Light behind a rail or over a ledge can be visible '
            'without a walkable path. Check for menus first. In the world, trace the approach back '
            'to the last junction. Try a short reverse or lateral move alone, then check clearance '
            'before advancing again. If the approach is hidden, inspect side and rear views while '
            'stationary. Verify displacement against nearby landmarks after the camera settles.'
        )
        self._show_approach(gray)
        if (event and counts[keys] >= 2 and event['state'] == 'stopped'
                and set(row['controls']) == set(keys)
                and not (row['dx'] or row['dy'] or row['stillness_reflex'] or state.get('held'))
                and not any(matches_view(old, gray) for old in self.inspected)):
            self.retries = keys

    def inspection_yaw(self, decision, drive, state, *, directions, width):
        """Augment only a centered camera request on a repeated, unbounded forward approach.

        The original walk executes. A further actual collision is required for the
        stationary side view. Actor-specified turns, detours and timing take precedence.
        """
        revolution = state.get('counts_per_revolution')
        if (not revolution or not width or not self.retries or self.retries != (directions.forward,)
                or decision.kind != 'drive' or decision.if_obstructed or decision.map_view
                or explicit_combat_intent(drive, decision=decision)
                or drive.aim_x is None or tuple(drive.keys) != self.retries
                or drive.view != 'pan' or not drive.travel or drive.keys_ms is not None
                or drive.review_ms is not None or drive.chunk or drive.watch or drive.icon_watch
                or drive.on_stillness or drive.stillness_resume or drive.stillness_yaw
                or drive.pitch or drive.observe_motion):
            return 0
        resolved, _ = resolve_camera_intent(
            drive, viewport_width=width, counts_per_revolution=revolution,
            counts_per_half=state.get('counts_per_half'))
        if resolved.yaw:
            return 0
        # Same quarter revolution as a stationary search step, over the
        # existing 450 ms stillness pan. Never resume the blocked hold.
        rate = round(revolution / 4 / .45)
        if not 0 < rate <= 4000:
            return 0
        return -rate if drive.aim_x < width / 2 else rate
