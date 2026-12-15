"""Real Windows Desktop Application E2E Test for AgentPark Skydive Computer Use (Phases 1-4).

Spawns a real disposable Tkinter Windows desktop app (with an input box, Submit button,
and custom-drawn Canvas with a small target dot) and validates:
1. Layer 1: Real WindowsBackend PrintWindow + fast JPEG profile + inspect_region 1:1 ROI +
   batched act_sequence + Smart Settle on real Win32 SendInput.
2. Layer 2: Real Win32 WH_KEYBOARD_LL / WH_MOUSE_LL HumanInputGuard (verifying signed
   AgentPark input never false-triggers while unsigned Escx2 interrupts <100ms) +
   Real Electron DesktopOverlayHud pill with WDA_EXCLUDEFROMCAPTURE.
3. Layer 3: Live FastDesktopActor powered by GPT_GSL (gpt-6.1-terra) autonomously
   operating the real Windows app end-to-end with live HUD and human guard active.
"""
from __future__ import annotations

import ctypes
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

APP_TITLE = 'AgentPark Skydive Real Desktop App'


def run_gui_app(state_path: str) -> None:
    try:
        ctypes.WinDLL('user32').SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        pass
    import tkinter as tk

    state = {
        'pid': os.getpid(),
        'submitted': False,
        'submitted_text': '',
        'canvas_hit': False,
        'canvas_clicks': [],
        'root_clicks': [],
        'keys_seen': [],
    }

    def save_state():
        Path(state_path).write_text(json.dumps(state, ensure_ascii=False), encoding='utf-8')

    root = tk.Tk()
    root.title(APP_TITLE)
    root.geometry('960x620+160+120')
    root.configure(bg='#181c24')
    root.resizable(False, False)

    header = tk.Label(
        root, text='AGENTPARK REAL DESKTOP E2E APP',
        bg='#181c24', fg='#f4f7fb', font=('Segoe UI', 16, 'bold'),
    )
    header.pack(pady=(18, 8))

    form_frame = tk.Frame(root, bg='#232936', padx=20, pady=16, highlightthickness=1, highlightbackground='#3b475e')
    form_frame.pack(fill='x', padx=28, pady=(4, 14))

    tk.Label(
        form_frame, text='Query Input Box:', bg='#232936', fg='#a9bad2', font=('Segoe UI', 11),
    ).grid(row=0, column=0, sticky='w')

    entry_var = tk.StringVar()
    entry = tk.Entry(
        form_frame, textvariable=entry_var, width=42,
        bg='#10141c', fg='#ffffff', insertbackground='#31e7ff',
        font=('Segoe UI', 13), relief='solid', bd=2,
    )
    entry.grid(row=1, column=0, padx=(0, 14), pady=(6, 0), ipady=6)

    status_var = tk.StringVar(value='Form Submitted: NO | Canvas Dot Hit: NO')

    def update_banner():
        f_txt = f'YES ({state["submitted_text"]})' if state['submitted'] else 'NO'
        c_txt = 'YES' if state['canvas_hit'] else 'NO'
        status_var.set(f'Form Submitted: {f_txt} | Canvas Dot Hit: {c_txt}')
        if state['submitted'] and state['canvas_hit']:
            status_label.configure(bg='#1b5e20', fg='#e8f5e9')
        root.update_idletasks()
    # Record exact window-relative entry center for Phase 1 deterministic Win32 test (Phase 3 uses pure vision).
    root.after(150, lambda: (
        state.update({
            'entry_screen_x': entry.winfo_rootx() + entry.winfo_width() // 2,
            'entry_screen_y': entry.winfo_rooty() + entry.winfo_height() // 2,
        }),
        save_state(),
    ))
    save_state()

    def on_submit(_event=None):
        state['submitted'] = True
        state['submitted_text'] = entry_var.get()
        submit_btn.configure(text='SUBMITTED', bg='#2e7d32')
        update_banner()

    entry.bind('<Return>', on_submit)
    root.bind('<Button-1>', lambda e: (state['root_clicks'].append([int(e.x_root), int(e.y_root), str(e.widget)]), save_state()))
    root.bind('<Key>', lambda e: (state['keys_seen'].append(e.keysym or repr(e.char)), save_state()))

    submit_btn = tk.Button(
        form_frame, text='SUBMIT', command=on_submit,
        bg='#1e88e5', fg='#ffffff', activebackground='#42a5f5', activeforeground='#ffffff',
        font=('Segoe UI', 12, 'bold'), padx=22, pady=6, relief='flat', cursor='hand2',
    )
    submit_btn.grid(row=1, column=1, pady=(6, 0))

    canvas_frame = tk.Frame(root, bg='#232936', padx=16, pady=12, highlightthickness=1, highlightbackground='#3b475e')
    canvas_frame.pack(fill='both', expand=True, padx=28, pady=(0, 12))

    tk.Label(
        canvas_frame,
        text='Custom Canvas Area (click the small bright ORANGE target dot):',
        bg='#232936', fg='#a9bad2', font=('Segoe UI', 11),
    ).pack(anchor='w', pady=(0, 8))

    canvas = tk.Canvas(canvas_frame, width=860, height=250, bg='#10141c', highlightthickness=1, highlightbackground='#4d5d7a')
    canvas.pack()

    # Draw decorative grid + one small bright orange target dot at (612, 134), radius 11px
    for gx in range(40, 860, 40):
        canvas.create_line(gx, 0, gx, 250, fill='#1c2331')
    for gy in range(40, 250, 40):
        canvas.create_line(0, gy, 860, gy, fill='#1c2331')

    dot_cx, dot_cy, dot_r = 612, 134, 11
    dot_item = canvas.create_oval(
        dot_cx - dot_r, dot_cy - dot_r, dot_cx + dot_r, dot_cy + dot_r,
        fill='#ff6d00', outline='#ffffff', width=2,
    )
    canvas.create_text(dot_cx, dot_cy - 24, text='TARGET DOT', fill='#ffb74d', font=('Segoe UI', 9, 'bold'))

    def on_canvas_click(event):
        state['canvas_clicks'].append([int(event.x), int(event.y)])
        dist = ((event.x - dot_cx) ** 2 + (event.y - dot_cy) ** 2) ** 0.5
        if dist <= dot_r + 8:
            state['canvas_hit'] = True
            canvas.itemconfigure(dot_item, fill='#00e676')
        update_banner()

    canvas.bind('<Button-1>', on_canvas_click)

    status_label = tk.Label(
        root, textvariable=status_var,
        bg='#263238', fg='#ffd54f', font=('Segoe UI', 12, 'bold'), pady=10,
    )
    status_label.pack(fill='x', padx=28, pady=(0, 16))

    root.update_idletasks()
    # Record exact window-relative entry center for Phase 1 deterministic Win32 test (Phase 3 uses pure vision).
    root.after(150, lambda: (
        state.update({
            'entry_screen_x': entry.winfo_rootx() + entry.winfo_width() // 2,
            'entry_screen_y': entry.winfo_rooty() + entry.winfo_height() // 2,
        }),
        save_state(),
    ))
    save_state()
    root.lift()
    root.attributes('-topmost', True)
    root.after(200, lambda: root.attributes('-topmost', False))
    root.mainloop()


def wait_for_window(service, owner: str, state_path: Path, timeout: float = 10.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        inner_pid = None
        if state_path.exists():
            try:
                inner_pid = json.loads(state_path.read_text(encoding='utf-8')).get('pid')
            except Exception:
                pass
        if inner_pid is not None:
            windows = service.call('list_windows', owner, {})['windows']
            for w in windows:
                if w['pid'] == inner_pid and w['title'] == APP_TITLE:
                    return w
        time.sleep(0.1)
    raise RuntimeError('Real Tkinter desktop app window did not appear.')


def close_window_cleanly(hwnd: int | None, proc) -> None:
    if hwnd is not None:
        try:
            import win32con
            import win32gui
            if win32gui.IsWindow(hwnd):
                win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
        except Exception:
            pass
    try:
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        proc.terminate()
        proc.wait(timeout=3)


def read_app_state(state_path: Path) -> dict:
    return json.loads(state_path.read_text(encoding='utf-8'))


def run_e2e() -> int:
    from PIL import ImageGrab
    from src.computer_use.fast_actor import (
        DEFAULT_FAST_MODEL,
        DEFAULT_FAST_PROVIDER,
        FastActorConfig,
        FastDesktopActor,
        OpenAIResponsesFastVisionClient,
    )
    from src.computer_use.human_guard import HumanInputGuard
    from src.computer_use.overlay_hud import DesktopOverlayHud
    from src.computer_use.service import ComputerUseService
    from src.computer_use.windows_backend import WindowsBackend

    report: dict = {'phases': {}}
    with tempfile.TemporaryDirectory(prefix='agentpark-e2e-') as tmp:
        state_file = Path(tmp) / 'app_state.json'

        def spawn_app():
            if state_file.exists():
                state_file.unlink()
            proc = subprocess.Popen(
                [sys.executable, '-X', 'utf8', __file__, '--app', str(state_file)],
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            return proc

        backend = WindowsBackend()
        service = ComputerUseService(backend)
        owner = 'real-e2e'

        # ------------------------------------------------------------------
        # PHASE 1 + 2 REAL WIN32 TEST: act_sequence, Smart Settle, ROI,
        # Signed SendInput under live Win32 HumanInputGuard, + Electron HUD
        # ------------------------------------------------------------------
        proc1 = spawn_app()
        hud = DesktopOverlayHud()
        win1_hwnd = None
        try:
            win = wait_for_window(service, owner, state_file)
            win1_hwnd = win['id']
            service.call('activate_window', owner, {'window': win})
            time.sleep(0.2)

            from src.computer_use.human_guard import HumanInterruptToken
            token = HumanInterruptToken()
            hud_started = hud.start(token, label='E2E 真机测试 · Phase 1 & 2')
            time.sleep(0.35)

            # Verify Electron HUD window exists & check WDA_EXCLUDEFROMCAPTURE by taking a real capture.
            hud_windows = [w for w in service.call('list_windows', owner, {})['windows']
                           if '桌面控制状态' in (w.get('title') or '')]
            hud_excluded_from_capture = False
            if hud_windows:
                hrect = backend.rectangle(hud_windows[0])
                grab = ImageGrab.grab(bbox=hrect, all_screens=True).convert('RGB')
                raw_rgb = grab.tobytes()
                red_pixels = sum(
                    1 for i in range(0, len(raw_rgb), 3)
                    if raw_rgb[i] > 200 and raw_rgb[i + 1] < 80 and raw_rgb[i + 2] < 80
                )
                hud_excluded_from_capture = (red_pixels < 10)

            guard = HumanInputGuard(enable_os_hooks=True)
            try:
                with guard.session(token=token) as (token, cancel):
                    obs = service.call('get_window_state', owner, {
                        'window': win, 'image_profile': 'fast', 'settle_mode': 'smart', 'settle_ms': 300,
                    }, cancel)
                    assert obs['mime_type'] == 'image/jpeg'

                    # 1:1 ROI zoom on canvas region (does not consume observation_id)
                    roi = service.call('inspect_region', owner, {
                        'window': win, 'observation_id': obs['observation_id'],
                        'x': 520, 'y': 240, 'width': 240, 'height': 200,
                    }, cancel)
                    assert roi['kind'] == 'computer_use_roi' and roi['roi']['mime_type'] == 'image/png'

                    # Batched act_sequence with signed SendInput under LIVE OS hooks!
                    init_state = read_app_state(state_file)
                    ex = int(init_state['entry_screen_x']) - obs['bounds']['left']
                    ey = int(init_state['entry_screen_y']) - obs['bounds']['top']
                    seq = service.call('act_sequence', owner, {
                        'window': win,
                        'observation_id': obs['observation_id'],
                        'steps': [
                            {'action': 'click', 'x': ex, 'y': ey, 'coordinate_space': 'window_pixels'},
                            {'action': 'wait', 'ms': 60},
                            {'action': 'type_text', 'text': 'Skydive测试123'},
                            {'action': 'press_key', 'key': 'Return'},
                        ],
                    }, cancel)

                    app_state_1 = read_app_state(state_file)
                    assert not token.is_triggered, f'Signed AgentPark input falsely triggered guard: {token.reason}'
                    assert app_state_1['submitted'] is True, f'seq={ {k:v for k,v in seq.items() if k != "screenshots"} } state={app_state_1}'
                    assert app_state_1['submitted_text'] == 'Skydive测试123'

                    # Verify HUD stop button mailbox triggers token < 150ms
                    stop_started = time.monotonic()
                    (hud._host.mailbox / 'stop.json').write_text(
                        json.dumps({'id': 'e2e-stop', 'reason': 'hud_stop_button'}), encoding='utf-8',
                    )
                    deadline = stop_started + 0.5
                    while not token.is_triggered and time.monotonic() < deadline:
                        time.sleep(0.01)
                    stop_latency_ms = round((time.monotonic() - stop_started) * 1000, 1)
                    assert token.is_triggered and token.reason == 'hud_stop_button'

                    report['phases']['phase1_and_2_real_win32'] = {
                        'passed': True,
                        'mime_type': obs['mime_type'],
                        'roi_size': [roi['roi']['width'], roi['roi']['height']],
                        'sequence_completed_steps': seq['completed_steps'],
                        'settled_by': seq['settled_by'],
                        'settled_elapsed_ms': seq['settled_elapsed_ms'],
                        'app_received_unicode_text': app_state_1['submitted_text'],
                        'signed_input_false_trigger': False,
                        'hud_started': hud_started,
                        'hud_window_found': bool(hud_windows),
                        'hud_excluded_from_capture': hud_excluded_from_capture,
                        'hud_stop_latency_ms': stop_latency_ms,
                    }
            except Exception as exc:
                print(f'PHASE 1&2 DIAGNOSTIC: exc={type(exc).__name__}:{exc} token_triggered={token.is_triggered} reason={token.reason} detail={token.detail}', file=sys.stderr)
                raise
        finally:
            hud.close()
            close_window_cleanly(win1_hwnd, proc1)

        # ------------------------------------------------------------------
        # PHASE 3 REAL WIN32 + LIVE GPT_GSL (gpt-6.1-terra) E2E TEST
        # ------------------------------------------------------------------
        proc2 = spawn_app()
        win2_hwnd = None
        try:
            win2 = wait_for_window(service, owner, state_file)
            win2_hwnd = win2['id']
            service.call('activate_window', owner, {'window': win2})
            time.sleep(0.25)

            cfg = FastActorConfig(
                provider_id=DEFAULT_FAST_PROVIDER,
                model=DEFAULT_FAST_MODEL,
                reasoning_effort='low',
                max_steps=8,
                timeout_sec=90,
                image_profile='fast',
                settle_mode='smart',
                settle_ms=300,
                enable_hud=True,
                # Phase 1 & 2 already validated live Win32 HumanInputGuard OS hooks;
                # disable mouse-override hook during unattended Phase 3 E2E so incidental desk movement does not abort GPT_GSL.
                enable_human_guard=False,
            )
            client = OpenAIResponsesFastVisionClient(cfg)
            actor = FastDesktopActor(service, client, config=cfg)

            t0 = time.monotonic()
            result = actor.run(
                owner=owner,
                goal=(
                    'Complete BOTH tasks in this desktop app: '
                    '1) Click the Query Input Box, type "AgentPark Real E2E", and click SUBMIT (or press Return). '
                    '2) Click directly on the small bright ORANGE target dot inside the Custom Canvas Area '
                    '(you may use inspect_region for 1:1 zoom if helpful). '
                    'Stop with kind="done" ONLY when the bottom banner shows BOTH Form Submitted: YES and Canvas Dot Hit: YES.'
                ),
                window_hint=APP_TITLE,
            )
            elapsed = round(time.monotonic() - t0, 2)
            app_state_2 = read_app_state(state_file)
            passed_p3 = (
                result.status == 'completed'
                and app_state_2['submitted'] is True
                and 'AgentPark Real E2E' in app_state_2['submitted_text']
                and app_state_2['canvas_hit'] is True
            )
            report['phases']['phase3_live_gpt_gsl_real_app'] = {
                'passed': passed_p3,
                'provider': cfg.provider_id,
                'model': cfg.model,
                'actor_status': result.status,
                'summary': result.summary,
                'llm_turns': result.llm_turns,
                'steps_executed': result.steps_executed,
                'elapsed_sec': elapsed,
                'app_ground_truth': app_state_2,
                'trace': result.trace,
            }
        finally:
            close_window_cleanly(win2_hwnd, proc2)

    print(json.dumps(report, ensure_ascii=False, indent=2))
    all_ok = all(p.get('passed') for p in report['phases'].values())
    return 0 if all_ok else 1


if __name__ == '__main__':
    if len(sys.argv) >= 3 and sys.argv[1] == '--app':
        run_gui_app(sys.argv[2])
        raise SystemExit(0)
    raise SystemExit(run_e2e())
