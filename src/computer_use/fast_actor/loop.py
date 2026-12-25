"""FastDesktopActor: lifecycle wrapper routing between live gameplay and desktop UI loops."""
from __future__ import annotations

import time
from typing import Any, Callable

from src.providers.provider_errors import ProviderTransportError
from src.runtime_cancellation import CancellationRequested
from ..contracts import ComputerUseError
from ..human_guard import GUARD_ERROR_REASONS, HumanInputGuard, HumanInterruptToken, HumanOverrideInterrupt
from ..overlay_hud import DesktopOverlayHud, acquire_shared_hud
from ..service import ComputerUseService
from .contracts import FastActorConfig, FastActorResult, FastVisionClient, SteeringQueue
from .desktop_runner import run_desktop_loop
from .live_runner import resolve_live_controls, run_live_session
from .safety_gate import SafetyConfirmationRequired
from .turn_control import RunCancellation, elapsed_ms
from .vision_response import VisualRequestError

_DEFAULT_OVERLAY_HUD = DesktopOverlayHud
_USER_INTERRUPT_REASONS = frozenset({'double_escape', 'hud_stop_button', 'voice_stop'})


class FastDesktopActor:
    """Unified visual executor for desktop UI tasks and 125Hz live gameplay."""

    def __init__(
        self,
        service: ComputerUseService,
        vision_client: FastVisionClient,
        *,
        config: FastActorConfig | None = None,
        human_guard: HumanInputGuard | None = None,
        hud: DesktopOverlayHud | None = None,
    ) -> None:
        self.service = service
        self.vision_client = vision_client
        self.config = config or FastActorConfig()
        self.human_guard = human_guard or HumanInputGuard(enable_os_hooks=self.config.enable_human_guard)
        self.hud = hud

    def run(
        self,
        *,
        owner: str,
        goal: str,
        window_hint: str = '',
        controls: Any = None,
        upstream_cancel: Any = None,
        interrupt_token: HumanInterruptToken | None = None,
        steering_queue: SteeringQueue | None = None,
        on_frame_event: Callable[[dict[str, Any]], None] | None = None,
        on_turn_log: Callable[[dict[str, Any]], None] | None = None,
    ) -> FastActorResult:
        started = time.perf_counter()
        steering = steering_queue or SteeringQueue()
        active_token = interrupt_token or HumanInterruptToken()

        hud = self.hud
        reused_shared_hud = hud is None and self.config.enable_hud and DesktopOverlayHud is _DEFAULT_OVERLAY_HUD
        if hud is None and self.config.enable_hud:
            hud = acquire_shared_hud() if reused_shared_hud else DesktopOverlayHud()

        hud_attached = False
        try:
            with self.service.controlling(), self.human_guard.session(upstream_cancel, token=active_token) as (token, cancel, monitor):
                run = RunCancellation(cancel, token)
                run.check()
                if hud is not None:
                    try:
                        hud_attached = hud.start(token, label=f'执行中: {goal[:28]}', required=True)
                    except CancellationRequested:
                        raise
                    except (OSError, RuntimeError, ValueError) as exc:
                        token.trigger('guard_failed', f'Cannot start desktop stop HUD: {exc}')
                    else:
                        if not hud_attached:
                            token.trigger('guard_failed', 'Cannot display desktop stop HUD.')
                    run.check()
                    self.service.add_listener(hud)

                if controls is not None:
                    if self.config.mode != 'drive':
                        raise ComputerUseError('Live gameplay controls require drive mode.')
                    live_controls = resolve_live_controls(controls)
                    return run_live_session(
                        service=self.service,
                        client=self.vision_client,
                        config=self.config,
                        owner=owner,
                        goal=goal,
                        window_hint=window_hint,
                        controls=live_controls,
                        run=run,
                        token=token,
                        steering=steering,
                        on_frame_event=on_frame_event,
                        on_turn_log=on_turn_log,
                    )

                return run_desktop_loop(
                    service=self.service,
                    client=self.vision_client,
                    config=self.config,
                    owner=owner,
                    goal=goal,
                    window_hint=window_hint,
                    run=run,
                    token=token,
                    monitor=monitor,
                    steering=steering,
                    on_frame_event=on_frame_event,
                    started=started,
                )
        except HumanOverrideInterrupt as exc:
            if exc.reason in GUARD_ERROR_REASONS:
                return FastActorResult(
                    status='error',
                    summary=str(exc),
                    elapsed_ms=elapsed_ms(started),
                    interrupt_reason=exc.reason,
                )
            if exc.reason in _USER_INTERRUPT_REASONS:
                return FastActorResult(
                    status='interrupted_by_user',
                    summary=str(exc),
                    elapsed_ms=elapsed_ms(started),
                    interrupt_reason=exc.reason,
                )
            return FastActorResult(
                status='stopped',
                summary=str(exc),
                elapsed_ms=elapsed_ms(started),
                interrupt_reason=exc.reason,
            )
        except SafetyConfirmationRequired as exc:
            return FastActorResult(
                status='needs_confirmation',
                summary=exc.reason,
                elapsed_ms=elapsed_ms(started),
                confirmation_reason=exc.reason,
            )
        except CancellationRequested as exc:
            reason = active_token.reason
            if reason in _USER_INTERRUPT_REASONS:
                return FastActorResult(
                    status='interrupted_by_user',
                    summary=active_token.detail or str(exc),
                    elapsed_ms=elapsed_ms(started),
                    interrupt_reason=reason,
                )
            return FastActorResult(
                status='stopped',
                summary=str(exc),
                elapsed_ms=elapsed_ms(started),
                interrupt_reason=reason,
            )
        except (ComputerUseError, VisualRequestError, ProviderTransportError) as exc:
            return FastActorResult(
                status='error',
                summary=str(exc),
                elapsed_ms=elapsed_ms(started),
            )
        finally:
            if hud is not None:
                if hud_attached:
                    self.service.remove_listener(hud)
                if reused_shared_hud:
                    if hud_attached:
                        hud.hide()
                elif not hud_attached:
                    hud.close()
                else:
                    hud.hide()
            close_fn = getattr(self.vision_client, 'close', None)
            if callable(close_fn):
                close_fn()
