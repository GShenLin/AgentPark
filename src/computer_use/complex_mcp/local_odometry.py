"""Lightweight 2D dead-reckoning odometry & visited-cell occupancy tracker for anti-loop 3D navigation."""
from __future__ import annotations

import math
from typing import Any

_CELL_SIZE = 1.6  # ~1.6 body-lengths (~2.4m) per occupancy cell


class LocalOdometryMap:
    """Tracks relative (x, y, heading_deg) pose and visited 2D grid cells to prevent circling dead ends."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.x = 0.0
        self.y = 0.0
        self.heading_deg = 0.0  # 0 = initial forward (+y), +90 = right (+x)
        self._visits: dict[tuple[int, int], int] = {(0, 0): 1}
        self._trail: list[tuple[int, int]] = [(0, 0)]
        self._steps_total = 0.0

    @staticmethod
    def _cell(x: float, y: float) -> tuple[int, int]:
        return (int(round(x / _CELL_SIZE)), int(round(y / _CELL_SIZE)))

    def observe_motion(
        self,
        *,
        camera_dx: int = 0,
        counts_per_360: float = 2100.0,
        move: list[str] | tuple[str, ...] = (),
        move_actual_sec: float = 0.0,
        world_shift: float = 0.0,
        forward_flow: float = 0.0,
        stuck: bool = False,
        ms_per_step_walk: float = 500.0,
        ms_per_step_sprint: float = 240.0,
    ) -> None:
        """Integrate calibrated camera yaw and verified visual locomotion into the local 2D map."""
        if camera_dx:
            self.heading_deg = (self.heading_deg + (float(camera_dx) / max(600.0, float(counts_per_360))) * 360.0) % 360.0

        keys = {str(k).lower() for k in move}
        if not keys or stuck or move_actual_sec <= 0.05:
            return
        # Scale nominal distance by visual flow confidence so wall-grinding never creates phantom travel.
        if world_shift < 0.012 and forward_flow < 0.018:
            return
        pace_ms = ms_per_step_sprint if 'shift' in keys else ms_per_step_walk
        est_steps = min(12.0, (float(move_actual_sec) * 1000.0) / max(140.0, float(pace_ms)))
        vis_scale = min(1.0, max(0.25, (world_shift * 14.0 + forward_flow * 6.0)))
        dist = est_steps * vis_scale

        fwd = (1.0 if 'w' in keys else 0.0) - (1.0 if 's' in keys else 0.0)
        lat = (1.0 if 'd' in keys else 0.0) - (1.0 if 'a' in keys else 0.0)
        norm = math.hypot(fwd, lat)
        if norm <= 1e-6:
            return
        fwd /= norm
        lat /= norm
        rad = math.radians(self.heading_deg)
        dx = dist * (fwd * math.sin(rad) + lat * math.cos(rad))
        dy = dist * (fwd * math.cos(rad) - lat * math.sin(rad))

        steps_sub = max(1, int(math.ceil(dist / 0.8)))
        for s in range(1, steps_sub + 1):
            frac = s / float(steps_sub)
            c = self._cell(self.x + dx * frac, self.y + dy * frac)
            if not self._trail or self._trail[-1] != c:
                self._visits[c] = self._visits.get(c, 0) + 1
                self._trail.append(c)
                if len(self._trail) > 80:
                    self._trail = self._trail[-80:]
        self.x += dx
        self.y += dy
        self._steps_total += dist

    def _probe_direction_visits(self, rel_deg: float) -> int:
        rad = math.radians((self.heading_deg + rel_deg) % 360.0)
        total = 0
        for d in (1.6, 3.2):
            c = self._cell(self.x + d * math.sin(rad), self.y + d * math.cos(rad))
            total += self._visits.get(c, 0)
        return total

    def telemetry(self) -> dict[str, Any]:
        cur_c = self._cell(self.x, self.y)
        cur_visits = self._visits.get(cur_c, 1)
        dir_scores = {
            'FRONT(0)': self._probe_direction_visits(0.0),
            'RIGHT(+90)': self._probe_direction_visits(90.0),
            'BACK(180)': self._probe_direction_visits(180.0),
            'LEFT(-90)': self._probe_direction_visits(-90.0),
        }
        unexplored = [k for k, v in dir_scores.items() if v == 0]
        out: dict[str, Any] = {
            'pos_steps': [round(self.x, 1), round(self.y, 1)],
            'heading_deg': int(round(self.heading_deg)) % 360,
            'cell_visits': cur_visits,
            'dir_visits': dir_scores,
        }
        if unexplored:
            out['unexplored_dirs'] = unexplored
        if cur_visits >= 3:
            hint_dirs = ', '.join(unexplored) if unexplored else min(dir_scores, key=lambda k: dir_scores[k])
            out['loop_warning'] = (
                f'REVISITED ZONE ({cur_visits}x)! Stop circling visited cells — pivot toward least-visited bearing: {hint_dirs}.'
            )
        return out
