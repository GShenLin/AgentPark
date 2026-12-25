"""Runtime session manager backing the thin Computer Use MCP server."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import threading
import time
from typing import Any, Callable
import uuid

from src.computer_use_settings import ComputerUseMcpSettings, ComputerUseSettings, load_computer_use_settings
from ..contracts import ComputerUseError
from ..fast_actor.live_runner import resolve_live_controls
from ..realtime.contracts import LIVE_ALL_CONTROLS, LivePolicy
from ..realtime.session import LiveGameSession
from ..runtime import get_service
from .recorder import AsyncMp4Recorder

_SAFE_LIVE_CONTROLS: frozenset[str] = frozenset(c for c in LIVE_ALL_CONTROLS if c not in ('esc', 'tab'))


@dataclass
class _ManagedLiveSession:
    session_id: str
    window_title: str
    session: Any
    recorder: AsyncMp4Recorder | None = None
    last_seq: int = 0
    created_at: float = field(default_factory=time.monotonic)
    last_touched: float = field(default_factory=time.monotonic)


class ComputerUseMcpRuntime:
    """Bridges MCP tool calls to ComputerUseService and persistent LiveGameSessions using project settings."""

    def __init__(
        self,
        *,
        service: Any | None = None,
        settings_loader: Callable[[], ComputerUseSettings] = load_computer_use_settings,
        session_factory: Callable[..., Any] | None = None,
        clock: Callable[[], float] = time.monotonic,
        owner: str = '',
    ) -> None:
        self._service = service
        self._settings_loader = settings_loader
        self._session_factory = session_factory or LiveGameSession
        self._clock = clock
        self._owner = owner or f'cu-mcp-{uuid.uuid4().hex[:8]}'
        self._lock = threading.Lock()
        self._sessions: dict[str, _ManagedLiveSession] = {}
        self._last_obs_by_window: dict[int, tuple[str, str, bool]] = {}

    def mcp_settings(self) -> ComputerUseMcpSettings:
        return self._settings_loader().mcp

    def _svc(self) -> Any:
        if self._service is None:
            self._service = get_service()
        return self._service

    def _resolve_window(self, window_hint: str = '') -> dict[str, Any]:
        windows = self._svc().call('list_windows', self._owner, {}, None)['windows']
        if not windows:
            raise ComputerUseError('No visible desktop windows found.')
        hint = str(window_hint or '').strip().lower()
        if hint:
            for win in windows:
                title = str(win.get('title') or '').lower()
                app = str(win.get('app') or '').lower()
                if hint in title or hint in app:
                    return win
            raise ComputerUseError(f'No visible window matched window_hint={window_hint!r}.')
        for win in windows:
            if win.get('is_foreground'):
                return win
        return windows[0]

    def _extract_inline_image(self, state: dict[str, Any]) -> tuple[str, str]:
        shots = state.get('screenshots') or []
        if not shots:
            return '', 'image/jpeg'
        first = shots[0]
        b64 = str(first.get('base64_image') or first.get('data') or '')
        mime = str(first.get('mime_type') or 'image/jpeg')
        return b64, mime

    def _prune_idle_sessions(self, timeout_sec: int) -> None:
        now = self._clock()
        expired: list[_ManagedLiveSession] = []
        with self._lock:
            for sid, item in list(self._sessions.items()):
                if (now - item.last_touched) >= timeout_sec:
                    expired.append(self._sessions.pop(sid))
        for item in expired:
            self._close_item(item)

    def _close_item(self, item: _ManagedLiveSession) -> dict[str, object] | None:
        try:
            item.session.close()
        finally:
            if item.recorder is not None:
                return item.recorder.close()
        return None

    def close_all(self) -> None:
        with self._lock:
            items = list(self._sessions.values())
            self._sessions.clear()
        for item in items:
            self._close_item(item)

    def _allowed_controls(self, requested: Any, cfg: ComputerUseMcpSettings) -> frozenset[str]:
        base = frozenset(LIVE_ALL_CONTROLS) if cfg.allowed_controls == 'all' else _SAFE_LIVE_CONTROLS
        if requested is None:
            return base
        resolved = frozenset(resolve_live_controls(requested))
        disallowed = sorted(resolved - base)
        if disallowed:
            raise ComputerUseError(
                f'Controls {disallowed} are blocked by Settings -> Computer Use (mcp.allowed_controls={cfg.allowed_controls!r}).'
            )
        return resolved

    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        cfg = self.mcp_settings()
        self._prune_idle_sessions(cfg.idle_session_timeout_sec)

        if name == 'cu_windows':
            return self._tool_windows(arguments)
        if name == 'cu_state':
            return self._tool_state(arguments, cfg)
        if name == 'cu_act':
            return self._tool_act(arguments, cfg)
        if name == 'cu_live_start':
            return self._tool_live_start(arguments, cfg)
        if name == 'cu_live_policy':
            return self._tool_live_policy(arguments)
        if name == 'cu_live_control':
            return self._tool_live_control(arguments)
        raise KeyError(f'Unknown Computer Use MCP tool: {name}')

    def _tool_windows(self, args: dict[str, Any]) -> dict[str, Any]:
        needle = str(args.get('filter') or '').strip().lower()
        windows = self._svc().call('list_windows', self._owner, {}, None)['windows']
        items = []
        for w in windows:
            title = str(w.get('title') or '')
            app = str(w.get('app') or '')
            if needle and needle not in title.lower() and needle not in app.lower():
                continue
            items.append({
                'id': w.get('id'),
                'title': title,
                'app': app,
                'is_foreground': bool(w.get('is_foreground')),
            })
        return _text_result({'windows': items, 'count': len(items)})

    def _capture_state(self, win: dict[str, Any], *, profile: str, include_text: bool = False) -> dict[str, Any]:
        state = self._svc().call(
            'get_window_state',
            self._owner,
            {
                'window': win, 'include_screenshot': True, 'include_text': include_text,
                'include_related': False, 'capture_mode': 'window',
                'settle_mode': 'none', 'settle_ms': 0, 'image_profile': profile,
            },
            None,
        )
        self._remember_obs(win, state, profile, has_image=True)
        return state

    def _remember_obs(self, win: dict[str, Any], state: dict[str, Any], profile: str, *, has_image: bool) -> None:
        win_id, obs_id = win.get('id'), str(state.get('observation_id') or '').strip()
        if isinstance(win_id, int) and obs_id:
            with self._lock:
                self._last_obs_by_window[win_id] = (obs_id, profile, has_image)

    def _tool_state(self, args: dict[str, Any], cfg: ComputerUseMcpSettings) -> dict[str, Any]:
        win = self._resolve_window(str(args.get('window_hint') or ''))
        if args.get('activate') and not win.get('is_foreground'):
            self._svc().call('activate_window', self._owner, {'window': win}, None)
            win = self._resolve_window(str(args.get('window_hint') or ''))
        include_elements = bool(args.get('include_elements', True))
        profile = str(args.get('image_profile') or cfg.default_image_profile)
        state = self._capture_state(win, profile=profile, include_text=include_elements)
        b64, mime = self._extract_inline_image(state)
        brief: dict[str, Any] = {
            'window': {'id': win.get('id'), 'title': win.get('title'), 'is_foreground': win.get('is_foreground')},
            'observation_id': state.get('observation_id'),
            'width': state.get('width'), 'height': state.get('height'), 'image_profile': profile,
        }
        if include_elements and state.get('accessibility') is not None:
            brief['accessibility'] = state.get('accessibility')
        return _image_result(brief, b64, mime)

    def _tool_act(self, args: dict[str, Any], cfg: ComputerUseMcpSettings) -> dict[str, Any]:
        steps = args.get('steps')
        if not isinstance(steps, list) or not steps:
            raise ComputerUseError('cu_act requires a non-empty steps list.')
        win = self._resolve_window(str(args.get('window_hint') or ''))
        if args.get('activate', True) and not win.get('is_foreground'):
            self._svc().call('activate_window', self._owner, {'window': win}, None)
            win = self._resolve_window(str(args.get('window_hint') or ''))
        return_shot = cfg.return_screenshot_on_act if args.get('return_screenshot') is None else bool(args['return_screenshot'])
        needs_image_obs = any(
            isinstance(s, dict) and s.get('action') not in {'press_key', 'type_text', 'wait'}
            for s in steps
        )
        explicit_profile = str(args.get('image_profile') or '').strip()
        win_id = win.get('id')
        cached = self._last_obs_by_window.get(win_id) if isinstance(win_id, int) else None
        profile = explicit_profile or (cached[1] if cached else cfg.default_image_profile)

        obs_id = ''
        if cached and ((not needs_image_obs) or (cached[1] == profile and cached[2])):
            obs_id = cached[0]
        if not obs_id:
            obs_id = str(self._capture_state(win, profile=profile).get('observation_id') or '')

        act_args: dict[str, Any] = {
            'window': win, 'observation_id': obs_id, 'steps': steps,
            'image_profile': profile, 'include_screenshot': return_shot,
        }
        if not return_shot:
            act_args.update(settle_mode='none', settle_ms=0)

        try:
            act_res = self._svc().call('act_sequence', self._owner, act_args, None)
        except ComputerUseError as exc:
            if cached and obs_id == cached[0] and _is_stale_observation_error(exc):
                act_args['observation_id'] = self._capture_state(win, profile=profile).get('observation_id')
                act_res = self._svc().call('act_sequence', self._owner, act_args, None)
            else:
                raise

        self._remember_obs(win, act_res, profile, has_image=return_shot)
        summary: dict[str, Any] = {
            'status': 'ok', 'window': win.get('title'), 'executed': len(steps),
            'observation_id': act_res.get('observation_id'),
            'width': act_res.get('width'), 'height': act_res.get('height'), 'image_profile': profile,
            'result': {k: v for k, v in act_res.items() if k != 'screenshots'},
        }
        if not return_shot:
            return _text_result(summary)
        b64, mime = self._extract_inline_image(act_res)
        if not b64:
            post = self._capture_state(win, profile=profile)
            summary.update(observation_id=post.get('observation_id'), width=post.get('width'), height=post.get('height'))
            b64, mime = self._extract_inline_image(post)
        return _image_result(summary, b64, mime)

    def _tool_live_start(self, args: dict[str, Any], cfg: ComputerUseMcpSettings) -> dict[str, Any]:
        win = self._resolve_window(str(args.get('window_hint') or ''))
        if not win.get('is_foreground'):
            self._svc().call('activate_window', self._owner, {'window': win}, None)
            win = self._resolve_window(str(args.get('window_hint') or ''))
        allowed = self._allowed_controls(args.get('controls'), cfg)
        obs_state = self._capture_state(win, profile=cfg.default_image_profile)
        target_win, obs = self._svc().actor_reference(self._owner, obs_state, None)
        recorder: AsyncMp4Recorder | None = None
        record_path = str(args.get('record_path') or '').strip()
        if record_path:
            fps = int(args.get('record_fps') or cfg.default_record_fps)
            rec_w = int(args.get('record_width') or cfg.default_record_width)
            recorder = AsyncMp4Recorder(record_path, fps=fps, out_width=rec_w)

        session = self._session_factory(
            self._svc().backend,
            target_win,
            obs,
            allowed,
            None,
            on_frame=recorder.push_frame if recorder is not None else None,
            max_encode_width=cfg.max_image_width,
            jpeg_quality=cfg.jpeg_quality,
        )
        session.start()
        sid = f'live-{uuid.uuid4().hex[:8]}'
        now = self._clock()
        with self._lock:
            self._sessions[sid] = _ManagedLiveSession(
                session_id=sid,
                window_title=str(target_win.get('title') or ''),
                session=session,
                recorder=recorder,
                created_at=now,
                last_touched=now,
            )
        return _text_result({
            'session_id': sid,
            'window': target_win.get('title'),
            'allowed_controls': sorted(allowed),
            'recording': record_path or None,
            'max_image_width': cfg.max_image_width,
            'jpeg_quality': cfg.jpeg_quality,
        })

    def _tool_live_policy(self, args: dict[str, Any]) -> dict[str, Any]:
        sid = str(args.get('session_id') or '').strip()
        raw_policy = args.get('policy')
        if not isinstance(raw_policy, dict):
            raise ComputerUseError('policy must be a JSON object.')
        with self._lock:
            item = self._sessions.get(sid)
            if item is None:
                raise ComputerUseError(f'Unknown or stopped live session_id={sid!r}.')
            item.last_touched = self._clock()
        policy = LivePolicy.model_validate(raw_policy)
        version = item.session.apply_policy(policy)
        return _text_result({
            'session_id': sid,
            'policy_version': version,
            'modes': sorted(policy.modes.keys()),
            'reflex_count': len(policy.all_reflexes()),
        })

    def _tool_live_control(self, args: dict[str, Any]) -> dict[str, Any]:
        action = str(args.get('action') or '').strip()
        if action == 'list':
            now = self._clock()
            with self._lock:
                rows = [
                    {
                        'session_id': s.session_id,
                        'window': s.window_title,
                        'age_sec': round(now - s.created_at, 1),
                        'recording': str(s.recorder.out_path) if s.recorder else None,
                    }
                    for s in self._sessions.values()
                ]
            return _text_result({'sessions': rows, 'count': len(rows)})

        sid = str(args.get('session_id') or '').strip()
        if not sid:
            raise ComputerUseError(f'session_id is required for action={action!r}.')

        if action == 'stop':
            with self._lock:
                item = self._sessions.pop(sid, None)
            if item is None:
                raise ComputerUseError(f'Unknown or already stopped live session_id={sid!r}.')
            rec_info = self._close_item(item)
            return _text_result({'session_id': sid, 'stopped': True, 'recording': rec_info})

        if action == 'status':
            with self._lock:
                item = self._sessions.get(sid)
                if item is None:
                    raise ComputerUseError(f'Unknown or stopped live session_id={sid!r}.')
                item.last_touched = self._clock()
            view = item.session.wait_for_frame(after_seq=item.last_seq, timeout_sec=2.0)
            item.last_seq = view.seq
            info = {
                'session_id': sid,
                'window': item.window_title,
                'seq': view.seq,
                'at_ms': view.at_ms,
                'width': view.width,
                'height': view.height,
                'input_summary': view.input_summary.to_brief(),
            }
            if bool(args.get('include_image', True)):
                return _image_result(info, view.b64_data, view.mime_type)
            return _text_result(info)

        raise ComputerUseError(f'Unsupported cu_live_control action: {action!r}.')


def _is_stale_observation_error(exc: Exception) -> bool:
    text = str(exc or '').lower()
    return any(
        token in text
        for token in ('observation', 'moved or resized', 'stale', 'expired', 'get_window_state')
    )


def _text_result(payload: dict[str, Any]) -> dict[str, Any]:
    return {'content': [{'type': 'text', 'text': json.dumps(payload, ensure_ascii=False)}], 'isError': False}


def _image_result(payload: dict[str, Any], b64_data: str, mime_type: str) -> dict[str, Any]:
    content: list[dict[str, Any]] = [{'type': 'text', 'text': json.dumps(payload, ensure_ascii=False)}]
    if b64_data:
        content.append({'type': 'image', 'mimeType': mime_type, 'data': b64_data})
    return {'content': content, 'isError': False}
