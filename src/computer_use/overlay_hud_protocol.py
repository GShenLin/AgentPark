"""Wire payload builders, strict receipt validation, and host-scoped state for DesktopOverlayHud."""
from __future__ import annotations

import logging

LOGGER = logging.getLogger(__name__)
DEFAULT_HUD_LABEL = 'AgentPark 正在控制桌面'


def build_hud_status(text: str, step: str, *, paused: bool = False) -> dict:
    return {
        'action': 'hud',
        'visible': True,
        'paused': paused,
        'text': '已暂停 · 单击 Esc 继续 / 双击停止' if paused else text[:80],
        'step': '已暂停' if paused else step[:24],
    }


def build_hud_hide_payload() -> dict:
    return {'action': 'hud', 'visible': False, 'text': '', 'step': '', 'paused': False}


def format_action_start(payload: dict) -> tuple[str, str]:
    method = payload.get('method', 'action')
    title = (payload.get('window') or {}).get('title') or ''
    total = payload.get('total_steps')
    label = f'正在操作 {title[:24]} ({method})' if title else f'正在执行 {method}'
    return label, (f'0/{total}' if total else '')


def format_sequence_step(payload: dict) -> tuple[str, str]:
    idx = int(payload.get('step_index', 0)) + 1
    total = int(payload.get('total_steps', 1))
    action = (payload.get('step') or {}).get('action', '')
    return f'正在执行桌面序列 · {action}', f'{idx}/{total}'


def reply_confirms_hidden(reply: object) -> bool:
    return isinstance(reply, dict) and reply.get('ok') is True and reply.get('hud_visible') is False


def _confirm_hud_ack(reply: object, *, expected_visible: bool, label: str, mismatch: str) -> None:
    if not isinstance(reply, dict):
        raise RuntimeError(f'{label} returned an invalid acknowledgement.')
    if reply.get('ok') is not True:
        raise RuntimeError(str(reply.get('error') or f'{label} was not acknowledged.'))
    if reply.get('hud_visible') is not expected_visible:
        raise RuntimeError(mismatch)


def confirm_hud_visible(reply: object) -> None:
    _confirm_hud_ack(
        reply,
        expected_visible=True,
        label='Desktop stop HUD',
        mismatch='Desktop stop HUD is not visible.',
    )


def confirm_hud_hidden(reply: object) -> None:
    _confirm_hud_ack(
        reply,
        expected_visible=False,
        label='Desktop stop HUD hide',
        mismatch='Desktop stop HUD did not confirm hidden state.',
    )


def send_start_show(host, payload: dict) -> tuple[bool, Exception | None]:
    reply = None
    try:
        reply = host.command(payload)
        confirm_hud_visible(reply)
        return False, None
    except Exception as exc:
        return reply_confirms_hidden(reply), exc


def send_hide_command(host) -> Exception | None:
    try:
        confirm_hud_hidden(host.command(build_hud_hide_payload()))
        return None
    except Exception as exc:
        LOGGER.warning('Desktop HUD hide failed: %s', exc)
        return exc


def send_annotation_command(host, drawing, bounds, cancel) -> None:
    from src.runtime_cancellation import raise_if_cancel_requested
    from .watch_annotations import project_drawing

    if host is None:
        raise RuntimeError('Observation HUD is no longer active.')
    command = project_drawing(drawing, bounds, host.displays)
    raise_if_cancel_requested(cancel)
    result = host.command(command)
    if drawing.action == 'replace' and not result.get('visible'):
        raise RuntimeError('Annotation host did not confirm visibility.')


def host_has_exited(host) -> bool:
    process = getattr(host, 'process', None)
    return process is not None and process.poll() is not None


def close_host(host, context: str = 'Failed to close exited desktop HUD host') -> None:
    try:
        host.close()
    except Exception as exc:
        LOGGER.warning('%s: %s', context, exc, exc_info=True)


def raise_or_log_baseline_error(exc: Exception, *, required: bool) -> None:
    if required:
        if isinstance(exc, ValueError):
            raise RuntimeError(f'Desktop stop signal unreadable: {exc}') from exc
        raise exc
    LOGGER.debug('Desktop HUD baseline unreadable: %s', exc)


class HudHostState:
    """Track host-scoped residual display state, cleanup eligibility, and signal deduplication ids."""

    def __init__(self) -> None:
        self.host = None
        self.cleanup_tokens: set = set()
        self.seen_stop_ids: set[str] = set()
        self.seen_pause_ids: set[str] = set()
        self.reset_tracking()

    def reset_tracking(self) -> None:
        self.may_be_visible = False
        self.last_hide_error: str | None = None
        self.seen_stop_ids.clear()
        self.seen_pause_ids.clear()
        self.cleanup_tokens.clear()

    def apply_hide_outcome(self, hide_error: Exception | None, token=None) -> None:
        self.may_be_visible = hide_error is not None
        self.last_hide_error = None if hide_error is None else str(hide_error)
        if hide_error is None:
            self.cleanup_tokens.clear()
        elif token is not None:
            self.cleanup_tokens.add(token)

    def apply_baseline(self, stop_id: str | None, pause_id: str | None) -> None:
        if stop_id is not None:
            self.seen_stop_ids.add(stop_id)
        if pause_id is not None:
            self.seen_pause_ids.add(pause_id)

    def claim_signal_id(self, kind: str, signal_id: str) -> bool:
        seen = self.seen_stop_ids if kind == 'stop' else self.seen_pause_ids
        if signal_id in seen:
            return False
        seen.add(signal_id)
        return True

    def pop_exited_host_locked(self, workers) -> object | None:
        if self.host is not None and host_has_exited(self.host):
            dead_host, self.host = self.host, None
            workers.retire_watcher_locked()
            self.reset_tracking()
            return dead_host
        return None


def cleanup_residual_on_start_failure(hud, host, expected_epoch: int) -> None:
    with hud._updates:
        if (
            hud._epoch != expected_epoch
            or hud._host_state.host is not host
            or not hud._host_state.may_be_visible
            or host_has_exited(host)
        ):
            return
    hide_error = send_hide_command(host)
    with hud._updates:
        if hud._epoch == expected_epoch and hud._host_state.host is host:
            hud._host_state.apply_hide_outcome(hide_error)


def deliver_or_defer_handoff(hud, token, handoff_notify, deferred_notifies: list[tuple[str, object]], dispatch_handoff) -> bool:
    """Handle baseline handoff notification; return True if current start must abort immediately."""
    if handoff_notify is None:
        return False
    h_kind, h_token = handoff_notify
    if h_token is token:
        if h_kind == 'stop':
            deferred_notifies.append(('stop', None))
            return True
        dispatch_handoff(hud, h_token, h_kind)
        hud._await_sync_target(h_token, need_active=False)
    else:
        dispatch_handoff(hud, h_token, h_kind)
    return False


def claim_start_exit_stop(hud, active_host, start_epoch: int, token, deferred_notifies: list[tuple[str, object]], try_claim_stop) -> None:
    if active_host is None or any(k == 'stop' for k, _ in deferred_notifies):
        return
    with hud._updates:
        check_exit_stop = (
            hud._host_state.host is active_host
            and (hud._draining_exited_epoch == start_epoch or host_has_exited(active_host))
        )
    if check_exit_stop and try_claim_stop(hud, None, active_host, start_epoch, token, from_start=True):
        deferred_notifies.append(('stop', None))


def handle_start_show_failure(hud, host, start_epoch: int, confirmed_hidden: bool, show_exc: Exception, *, required: bool) -> None:
    if confirmed_hidden:
        with hud._updates:
            if hud._epoch == start_epoch and hud._host_state.host is host:
                hud._host_state.apply_hide_outcome(None)
    else:
        cleanup_residual_on_start_failure(hud, host, start_epoch)
    if required:
        raise show_exc
    LOGGER.debug('Desktop HUD start skipped: %s', show_exc)


def _read_dead_host_stop(host, seen_stop_ids: set[str], read_active_stop) -> str | None:
    try:
        stop_id = read_active_stop(host.mailbox / 'stop.json')
    except (OSError, ValueError) as exc:
        LOGGER.debug('Desktop stop read on exited host skipped: %s', exc)
        return None
    return stop_id if (stop_id and stop_id not in seen_stop_ids) else None


def prepare_host_and_baseline(
    hud,
    start_epoch: int,
    token,
    prev_host,
    prev_token,
    *,
    required: bool,
    read_stop,
    read_pause,
    read_active_stop,
    dispatch_handoff,
):
    with hud._updates:
        prev_seen_stops = (
            set(hud._host_state.seen_stop_ids)
            if (prev_token is not None and prev_host is hud._host_state.host)
            else None
        )
        dead_host, host = hud._host_state.pop_exited_host_locked(hud._workers), hud._host_state.host
    if dead_host is not None:
        dead_stop = False
        if prev_token is not None and prev_host is dead_host and prev_seen_stops is not None:
            if _read_dead_host_stop(dead_host, prev_seen_stops, read_active_stop):
                with hud._updates:
                    if not hud._stop_already_claimed_locked(prev_token):
                        hud._record_pending_signal_locked(prev_token, 'stop')
                        dead_stop = True
        close_host(dead_host)
        if dead_stop:
            if prev_token is token:
                return None, ('stop', prev_token)
            dispatch_handoff(hud, prev_token, 'stop')
    if host is None:
        try:
            created = hud._host_factory()
        except Exception as exc:
            if required:
                raise
            LOGGER.debug('Desktop HUD unavailable: %s', exc)
            return None, None
        with hud._updates:
            orphaned = created if hud._epoch != start_epoch else None
            if orphaned is None:
                hud._host_state.host = host = created
                hud._host_state.reset_tracking()
        if orphaned is not None:
            close_host(orphaned)
            return None, None
    try:
        stop_id = read_stop(host.mailbox / 'stop.json')
    except (OSError, ValueError) as exc:
        cleanup_residual_on_start_failure(hud, host, start_epoch)
        raise_or_log_baseline_error(exc, required=required)
        return None, None
    claimed_prev_stop = False
    if stop_id and prev_token is not None and prev_host is host:
        with hud._updates:
            if hud._epoch == start_epoch and hud._host_state.host is host and hud._host_state.claim_signal_id('stop', stop_id):
                hud._record_pending_signal_locked(prev_token, 'stop')
                claimed_prev_stop = True
        if claimed_prev_stop:
            if prev_token is token:
                return None, ('stop', prev_token)
            dispatch_handoff(hud, prev_token, 'stop')
    try:
        pause_id = read_pause(host.mailbox / 'pause.json')
    except ValueError as exc:
        LOGGER.debug('Desktop pause baseline unreadable: %s', exc)
        pause_id = None
    except OSError as exc:
        cleanup_residual_on_start_failure(hud, host, start_epoch)
        raise_or_log_baseline_error(exc, required=required)
        return None, None
    with hud._updates:
        if hud._epoch != start_epoch or hud._host_state.host is not host:
            return None, None
        handoff_notify = None
        if prev_token is not None and prev_host is host:
            if (
                not claimed_prev_stop
                and pause_id
                and not hud._stop_already_claimed_locked(prev_token)
                and hud._host_state.claim_signal_id('pause', pause_id)
            ):
                hud._record_pending_signal_locked(prev_token, 'pause')
                handoff_notify = ('pause', prev_token)
            else:
                hud._host_state.apply_baseline(None, pause_id)
        else:
            hud._host_state.apply_baseline(stop_id, pause_id)
        return host, handoff_notify


def execute_hide(hud, token) -> bool:
    with hud._updates:
        if token is not None:
            if hud._draining_start_epoch is not None and hud._token is token:
                hud._updates.wait_for(lambda: hud._draining_start_epoch is None or hud._token is not token)
            if hud._start_owner is not None:
                return False
            owns_cleanup = (
                hud._token is None
                and hud._waiting_starts == 0
                and hud._host_state.may_be_visible
                and token in hud._host_state.cleanup_tokens
            )
            if hud._token is not token and not owns_cleanup:
                return False
        elif not hud._visible and not hud._host_state.may_be_visible and hud._start_owner is None and hud._waiting_starts == 0:
            return True
        hide_epoch, old_unsub = hud._detach_active_locked()
    if callable(old_unsub):
        old_unsub()
    with hud._updates:
        hud._updates.wait_for(lambda: not hud._writing)
        if hud._epoch != hide_epoch or (token is not None and hud._start_owner is not None):
            return False
        if hud._host_state.host is None or host_has_exited(hud._host_state.host):
            hud._host_state.apply_hide_outcome(None)
            return True
        host, hud._writing = hud._host_state.host, True
    hide_error = send_hide_command(host)
    with hud._updates:
        if hud._epoch == hide_epoch and hud._host_state.host is host:
            hud._host_state.apply_hide_outcome(hide_error, token=token)
        hud._writing = False
        hud._updates.notify_all()
    return hide_error is None
