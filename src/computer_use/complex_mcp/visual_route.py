"""Sparse ORB-geometric landmark graph & shortest-path BFS runback memory for 3D navigation."""
from __future__ import annotations

from collections import deque
from dataclasses import asdict, dataclass, field
import json
from pathlib import Path
import re
import time
from typing import Any

import numpy as np

from ..realtime.contracts import LivePolicy
from ..realtime.flash_detector import measure_bar_fill_and_validity
from ..realtime.local_reflex import _roi_bounds, _slice_roi
from .local_nav import DepthCorridorPilot, choose_clearance_side, execute_obstacle_slide
from .orb_landmarks import OrbSignature, extract_orb_signature, match_orb_signatures
from .window_lease import default_lease_dir

_SAFE_KEY_RE = re.compile(r'[^a-zA-Z0-9._-]+')
_MAX_NODES = 64
_MAX_EDGES_PER_NODE = 6


@dataclass
class RouteEdge:
    to_node: int
    camera_dx: int
    camera_dy: int
    camera_ms: int
    move: list[str]
    move_ms: int


@dataclass
class LandmarkNode:
    node_id: int
    sig: OrbSignature
    reached_goal: bool = False
    edges: list[RouteEdge] = field(default_factory=list)


class VisualRouteMemory:
    """Sparse ORB-geometric landmark graph: deduplicates stuck frames and replays shortest BFS path to goal."""

    def __init__(self, window_key: str, *, store_dir: Path | None = None) -> None:
        self._window_key = str(window_key or '').strip()
        self._dir = store_dir or default_lease_dir()
        safe = _SAFE_KEY_RE.sub('_', self._window_key or 'default').strip('_') or 'default'
        self._path = self._dir / f'landmarks-{safe}.json'
        self._nodes: dict[int, LandmarkNode] = {}
        self._next_id = 1
        self._last_node_id: int | None = None
        self._replay_history: dict[int, list[float]] = {}
        self._node_cooldown_until: dict[int, float] = {}
        self._load()

    def _load(self) -> None:
        if not self._window_key:
            return
        try:
            data = json.loads(self._path.read_text(encoding='utf-8'))
        except (FileNotFoundError, OSError, json.JSONDecodeError):
            return
        if not isinstance(data, dict) or not isinstance(data.get('nodes'), list):
            return
        for item in data['nodes'][-_MAX_NODES:]:
            if not isinstance(item, dict):
                continue
            sig = OrbSignature.from_dict(item.get('sig') or {})
            if sig is None:
                continue
            nid = int(item.get('node_id') or 0)
            if nid <= 0:
                continue
            edges = [
                RouteEdge(
                    to_node=int(e['to_node']),
                    camera_dx=int(e.get('camera_dx') or 0),
                    camera_dy=int(e.get('camera_dy') or 0),
                    camera_ms=int(e.get('camera_ms') or 180),
                    move=[str(k) for k in (e.get('move') or [])],
                    move_ms=max(200, min(4000, int(e.get('move_ms') or 800))),
                )
                for e in (item.get('edges') or [])[:_MAX_EDGES_PER_NODE]
                if isinstance(e, dict) and e.get('move')
            ]
            self._nodes[nid] = LandmarkNode(node_id=nid, sig=sig, reached_goal=bool(item.get('reached_goal')), edges=edges)
            self._next_id = max(self._next_id, nid + 1)

    def _save(self) -> None:
        if not self._window_key:
            return
        try:
            self._dir.mkdir(parents=True, exist_ok=True)
            payload = {
                'version': 2,
                'nodes': [
                    {
                        'node_id': n.node_id,
                        'sig': n.sig.to_dict(),
                        'reached_goal': n.reached_goal,
                        'edges': [asdict(e) for e in n.edges[-_MAX_EDGES_PER_NODE:]],
                    }
                    for n in list(self._nodes.values())[-_MAX_NODES:]
                ],
            }
            self._path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
        except OSError:
            pass

    @property
    def node_count(self) -> int:
        return len(self._nodes)

    @property
    def goal_count(self) -> int:
        return sum(1 for n in self._nodes.values() if n.reached_goal)

    def _find_matching_node(self, sig: OrbSignature, *, min_inliers: int = 16) -> tuple[int | None, int, float, float]:
        best_id: int | None = None
        best_inl, best_dx, best_dy = 0, 0.0, 0.0
        for nid, node in self._nodes.items():
            inl, mdx, mdy = match_orb_signatures(sig, node.sig)
            if inl > best_inl:
                best_inl, best_id, best_dx, best_dy = inl, nid, mdx, mdy
        if best_id is None or best_inl < min_inliers:
            return None, 0, 0.0, 0.0
        return best_id, best_inl, best_dx, best_dy

    def _get_or_create_node(self, sig: OrbSignature) -> int:
        nid, _, _, _ = self._find_matching_node(sig, min_inliers=16)
        if nid is not None:
            return nid
        # Evict oldest non-goal node only when exceeding sparse capacity.
        if len(self._nodes) >= _MAX_NODES:
            for old_id in list(self._nodes.keys()):
                if not self._nodes[old_id].reached_goal:
                    self._nodes.pop(old_id, None)
                    break
        nid = self._next_id
        self._next_id += 1
        self._nodes[nid] = LandmarkNode(node_id=nid, sig=sig)
        return nid

    def record_transition(
        self,
        *,
        start_bgra: np.ndarray | None,
        end_bgra: np.ndarray | None,
        policy: LivePolicy,
        world_shift: float,
        forward_flow: float,
        stuck: bool,
    ) -> bool:
        """Insert/deduplicate sparse ORB landmarks and record a verified directed transition edge."""
        if start_bgra is None or end_bgra is None or stuck or not policy.move or policy.repeat:
            return False
        if world_shift < 0.04 and forward_flow < 0.07:
            return False
        s_sig = extract_orb_signature(start_bgra)
        e_sig = extract_orb_signature(end_bgra)
        if s_sig is None or e_sig is None:
            return False
        u = self._get_or_create_node(s_sig)
        v = self._get_or_create_node(e_sig)
        self._last_node_id = v
        if u == v:
            return False
        edge = RouteEdge(
            to_node=v,
            camera_dx=policy.camera_dx,
            camera_dy=policy.camera_dy,
            camera_ms=policy.camera_ms,
            move=list(policy.move),
            move_ms=int(policy.move_ms or 1200),
        )
        node_u = self._nodes[u]
        node_u.edges = [e for e in node_u.edges if e.to_node != v][-(_MAX_EDGES_PER_NODE - 1):] + [edge]
        self._save()
        return True

    def mark_goal_reached(self, bgra: np.ndarray | None = None) -> None:
        """Mark the current verified combat/goal landmark node as a BFS target."""
        nid = self._last_node_id
        if bgra is not None:
            sig = extract_orb_signature(bgra)
            if sig is not None:
                nid = self._get_or_create_node(sig)
                if self._last_node_id is not None and self._last_node_id != nid and self._last_node_id in self._nodes:
                    prev = self._nodes[self._last_node_id]
                    if not any(e.to_node == nid for e in prev.edges):
                        prev.edges.append(RouteEdge(to_node=nid, camera_dx=0, camera_dy=0, camera_ms=180, move=['w', 'shift'], move_ms=900))
                self._last_node_id = nid
        if nid is not None and nid in self._nodes and not self._nodes[nid].reached_goal:
            self._nodes[nid].reached_goal = True
            self._save()

    def _shortest_path_to_goal(self, start_id: int) -> list[RouteEdge] | None:
        if start_id not in self._nodes or self._nodes[start_id].reached_goal:
            return None
        queue: deque[tuple[int, list[RouteEdge]]] = deque([(start_id, [])])
        visited = {start_id}
        while queue:
            cur_id, path = queue.popleft()
            if len(path) >= 12:
                continue
            for edge in self._nodes[cur_id].edges:
                nxt = edge.to_node
                if nxt not in self._nodes or nxt in visited:
                    continue
                new_path = path + [edge]
                if self._nodes[nxt].reached_goal:
                    return new_path
                visited.add(nxt)
                queue.append((nxt, new_path))
        return None

    def match_frame(self, bgra: np.ndarray | None, *, min_inliers: int = 12) -> dict[str, Any] | None:
        """Match current frame against the sparse ORB landmark graph and compute shortest BFS path to goal."""
        if bgra is None or not self._nodes or self.goal_count == 0:
            return None
        sig = extract_orb_signature(bgra)
        if sig is None:
            return None
        nid, inliers, mdx, mdy = self._find_matching_node(sig, min_inliers=min_inliers)
        if nid is None:
            return None
        if time.monotonic() < self._node_cooldown_until.get(nid, 0.0):
            return None
        path = self._shortest_path_to_goal(nid)
        if not path:
            return None
        return {
            'matched_node': nid,
            'inliers': inliers,
            'steps_remaining': len(path),
            'align_dx_px': mdx,
            'align_dy_px': mdy,
            'crop_w': sig.crop_w,
            'crop_h': sig.crop_h,
            'hint': f'ORB landmark #{nid} matched ({inliers} inliers, {len(path)} shortest steps to target). Set replay_route=true.',
        }

    def replay_from_match(
        self,
        task: Any,
        *,
        match: dict[str, Any],
        live_session: Any,
        flight: Any,
        calibrator: Any,
        lease: Any = None,
        stop_bar_rois: dict[str, Any] | None = None,
        armed_combat_policy: Any = None,
        max_steps: int = 5,
    ) -> dict[str, Any]:
        """Auto-align from ORB geometric shift and replay shortest BFS path with 8Hz SegFormer lane-keeping."""
        from .event_handoff import is_combat_hud_present, trigger_combat_handoff_if_needed
        from .semantic_lane import SemanticLanePilot

        started = time.monotonic()
        init_f = getattr(live_session, 'latest_frame', lambda: None)()
        hud_present_at_start = is_combat_hud_present(init_f.pixels if init_f is not None else None, flight=flight, stop_bar_rois=stop_bar_rois)
        nid = int(match.get('matched_node') or 0)
        hist = [t for t in self._replay_history.get(nid, []) if (started - t) < 30.0]
        hist.append(started)
        self._replay_history[nid] = hist
        if len(hist) >= 2:
            self._node_cooldown_until[nid] = started + 35.0
        path = self._shortest_path_to_goal(nid)
        if not path:
            return {'route': 'live_policy', 'action': 'replay_route', 'steps_executed': 0, 'stop_reason': 'no_path'}

        cpx = float(getattr(calibrator, 'counts_per_screen_x', 620.0))
        cpy = float(getattr(calibrator, 'counts_per_screen_y', 180.0))
        cw = max(64, int(match.get('crop_w') or 900))
        ch = max(48, int(match.get('crop_h') or 350))
        adx = int(round(max(-420.0, min(420.0, (float(match.get('align_dx_px') or 0.0) / float(cw)) * cpx))))
        ady = int(round(max(-120.0, min(120.0, (float(match.get('align_dy_px') or 0.0) / float(ch)) * cpy * 0.65))))
        if abs(adx) >= 15 or abs(ady) >= 12:
            live_session.apply_policy(LivePolicy(camera_dx=adx, camera_dy=ady, camera_ms=160, keep_reflexes=True, keep_modes=True))
            task.wake_event.wait(timeout=0.22)

        executed = 0
        stop_reason = 'batch_done'
        pilot = SemanticLanePilot((0.5, 0.45))
        for edge in path[: max(1, int(max_steps))]:
            if task.stop_event.is_set() or task.wake_event.is_set():
                stop_reason = 'interrupted'
                break
            if lease is not None and not lease.check_owner()[0]:
                live_session.apply_policy(LivePolicy())
                stop_reason = 'lease_preempted'
                break
            step_policy = LivePolicy(
                move=list(edge.move), move_ms=edge.move_ms,
                camera_dx=edge.camera_dx, camera_dy=edge.camera_dy, camera_ms=edge.camera_ms,
                keep_reflexes=True, keep_modes=True,
            )
            cam_dur = (edge.camera_ms / 1000.0 + 0.08) if (abs(edge.camera_dx) >= 60 or abs(edge.camera_dy) >= 60) else 0.0
            total_sec = cam_dur + edge.move_ms / 1000.0 + 0.15
            if flight is not None:
                flight.reset_round(monitor_move=True, monitor_forward=('w' in edge.move), move_duration_sec=total_sec, grace_sec=max(0.35, cam_dur + 0.30))
            live_session.apply_policy(step_policy)
            executed += 1

            step_deadline = time.monotonic() + total_sec
            next_depth = time.monotonic() + cam_dur + 0.25
            slid = False
            while time.monotonic() < step_deadline and not task.stop_event.is_set() and not task.wake_event.is_set():
                cur_f = getattr(live_session, 'latest_frame', lambda: None)()
                if stop_bar_rois and cur_f is not None and not hud_present_at_start:
                    fired, handoff_reason = trigger_combat_handoff_if_needed(
                        task, frame_pixels=cur_f.pixels, live_session=live_session, flight=flight,
                        stop_bar_rois=stop_bar_rois, armed_combat_policy=armed_combat_policy,
                        hud_present_at_start=hud_present_at_start,
                    )
                    if fired:
                        stop_reason = handoff_reason
                        break
                if cur_f is not None and time.monotonic() >= next_depth:
                    next_depth = time.monotonic() + 0.14
                    sdx = pilot.step(cur_f.pixels, counts_per_screen_x=cpx, counts_per_360=calibrator.counts_per_360)
                    if sdx != 0 and callable(getattr(live_session, 'nudge_camera', None)):
                        live_session.nudge_camera(sdx, 0, 120)
                if flight is not None and flight.is_stuck():
                    if not slid:
                        side = choose_clearance_side(cur_f.pixels) if cur_f is not None else 'd'
                        execute_obstacle_slide(
                            task, live_session=live_session, flight=flight,
                            base_policy=step_policy, counts_per_360=calibrator.counts_per_360, slide_side=side,
                        )
                        slid = True
                    else:
                        live_session.apply_policy(LivePolicy(keep_reflexes=True, keep_modes=True))
                        stop_reason = 'stuck_during_replay'
                        break
                task.wake_event.wait(timeout=min(0.08, max(0.015, step_deadline - time.monotonic())))
            if stop_reason in ('combat_hud_appeared', 'auto_combat_handoff', 'stuck_during_replay', 'interrupted', 'lease_preempted'):
                break

        return {
            'route': 'live_policy',
            'action': 'replay_route',
            'steps_executed': executed,
            'stop_reason': stop_reason,
            'elapsed_sec': round(time.monotonic() - started, 2),
        }

    @staticmethod
    def _any_bar_present(bgra: np.ndarray, rois: dict[str, Any], image_size: tuple[int, int]) -> bool:
        from ..realtime.contracts import Box

        fh, fw = bgra.shape[:2]
        if fw <= 0 or fh <= 0:
            return False
        sx = fw / max(1, image_size[0])
        sy = fh / max(1, image_size[1])
        for name, raw_box in rois.items():
            lname = str(name).lower()
            if 'boss' not in lname and 'enemy' not in lname:
                continue
            box = raw_box if isinstance(raw_box, Box) else (Box(**raw_box) if isinstance(raw_box, dict) else None)
            if box is None:
                continue
            roi = _slice_roi(bgra, box, sx, sy)
            bounds = _roi_bounds(bgra, box, sx, sy)
            fill, valid = measure_bar_fill_and_validity(roi, full_bgra=bgra, bounds=bounds)
            if roi.size > 0 and valid and fill >= 0.15:
                return True
        return False
