"""Opt-in end-to-end bench: Computer Use only, exclusively against our own fixture HWND."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def exercise(hwnd, ready, result):
    from src.computer_use.realtime.feedback import distribution
    from src.tool.base_tool import BaseTool
    from src.tool.tool_tasks import tool_task_scope
    agent = SimpleNamespace(config={}, _agentpark_node_directory=str(ROOT))
    tools = BaseTool(agent)
    tools.addTool('computer_use_tools')

    def call(name, **args):
        response = tools.execute_tool_result(name, args)
        if response.status == 'running':
            return response.result
        return json.loads(response.model_output())

    with tool_task_scope(agent):
        window = next(w for w in call('list_windows')['windows'] if w['id'] == hwnd and w['pid'] == os.getpid())
        if not window['is_foreground']:
            state = call('activate_window', window=window)
            if not state.get('window', {}).get('is_foreground'):
                raise RuntimeError('Fixture could not obtain focus: '+str(state.get('error')))
        state = call('get_window_state', window=window, include_related=False, settle_mode='none')
        if (state.get('width'), state.get('height')) != (640, 240):
            raise RuntimeError('Expected 640x240 disposable test canvas; no input.')
        template = dict(x=32, y=48, width=64, height=64)
        policy = dict(target=template, anchor=template, search=dict(x=120,y=20,width=400,height=160),
                      zone=dict(x=200,y=40,width=120,height=110), control='space', max_actions=12,
                      tuning=dict(hold_ms=80, cooldown_ms=250, paused=True))
        run = call('start_realtime_session', window=window, observation_id=state['observation_id'],
                   policy=policy, duration_sec=9)
        if run.get('status') != 'running':
            raise RuntimeError(str(run))
        task_id = run['task_id']
        state = call('read_realtime_session', task_id=task_id, limit=1)
        if not state.get('screenshots') or state['latest']['match']['anchor_score'] < .91:
            raise RuntimeError(str(state.get('latest', state.get('error'))))
        update = call('update_realtime_policy', task_id=task_id, expected_revision=0, changes={'paused':False})
        if update.get('revision') != 1:
            raise RuntimeError(str(update))
        ready.set()
        final = call('wait_tool_task', task_id=task_id, wait_seconds=13)
        print(json.dumps(final, ensure_ascii=False), flush=True)
        print('paint_to_wm_keydown_ms', distribution(result['latency']), 'keyup', result['up'],
              'unexpected', result['unexpected'], flush=True)
        if (final.get('status') != 'success' or final.get('held') or final.get('cleanup_status') != 'complete'
                or not (final.get('actions') == result['up'] == len(result['latency']) == 12)
                or result['unexpected']):
            raise RuntimeError('Input count, release, or session result mismatch.')


def main():
    import ctypes
    import win32api
    import win32event
    import win32con as wc
    import win32gui as gui
    ctypes.windll.user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))
    ready = threading.Event()
    done = threading.Event()
    errors = []
    result = dict(latency=[], up=0, unexpected=0)
    painted = None
    active = False
    tick = 0
    black = gui.GetStockObject(wc.BLACK_BRUSH)
    white = gui.GetStockObject(wc.WHITE_BRUSH)

    def marker(dc, x):
        gui.FillRect(dc, (x,48,x+64,112), white)
        gui.FillRect(dc, (x+7,55,x+57,105), black)
        gui.FillRect(dc, (x+16,64,x+27,93), white)
        gui.FillRect(dc, (x+16,89,x+45,99), white)

    def draw(dc):
        gui.FillRect(dc, (0,0,640,240), black)
        marker(dc, 32)
        marker(dc, 230 if active else 400)
        gui.FillRect(dc, (tick%600,206,tick%600+24,216), white)
        gui.SetTextColor(dc, 0xffffff)
        gui.SetBkMode(dc, wc.TRANSPARENT)
        gui.DrawText(dc, 'AgentPark   |   Reflex validation   •   Space only', -1, (24,155,620,200), 0)

    def proc(hwnd, msg, wp, lp):
        nonlocal painted
        if msg == wc.WM_KILLFOCUS:
            print('Fixture lost focus to window', wp, flush=True)
        if msg == wc.WM_PAINT:
            dc, paint = gui.BeginPaint(hwnd)
            try:
                draw(dc)
            finally:
                gui.EndPaint(hwnd, paint)
            return 0
        if msg == wc.WM_PRINTCLIENT:
            draw(wp)
            return 0
        if msg == wc.WM_KEYDOWN and wp == wc.VK_SPACE:
            if painted is not None and active:
                result['latency'].append(round((time.perf_counter()-painted)*1000, 3))
                painted = None
            else:
                result['unexpected'] += 1
            return 0
        if msg == wc.WM_KEYUP and wp == wc.VK_SPACE:
            result['up'] += 1
            return 0
        return gui.DefWindowProc(hwnd, msg, wp, lp)

    cls = gui.WNDCLASS()
    cls.lpszClassName = 'AgentParkReflexBoard'
    cls.lpfnWndProc = proc
    cls.hInstance = win32api.GetModuleHandle(None)
    gui.RegisterClass(cls)
    hwnd = gui.CreateWindowEx(wc.WS_EX_APPWINDOW, cls.lpszClassName, 'AgentPark Reflex Board', wc.WS_POPUP,
                            200, 180, 640, 240, 0, 0, cls.hInstance, None)
    gui.ShowWindow(hwnd, wc.SW_SHOW)
    gui.UpdateWindow(hwnd)

    def run():
        try:
            exercise(hwnd, ready, result)
        except Exception as exc:
            errors.append(exc)
        finally:
            done.set()

    start = time.perf_counter()
    delay = int(sys.argv[1]) if len(sys.argv)>1 else 3
    thread = threading.Thread(target=run)
    epoch = None
    while not done.is_set() and gui.IsWindow(hwnd):
        gui.PumpWaitingMessages()
        now = time.perf_counter()
        if not thread.ident and now >= start+delay:
            thread.start()
        if ready.is_set() and epoch is None:
            epoch = now+.25
        visible = epoch is not None and 0 <= now-epoch < 7.2 and (now-epoch) % .6 < .29
        if visible != active:
            active = visible
            painted = now if active else None
        tick += 4
        gui.InvalidateRect(hwnd, None, False)
        gui.UpdateWindow(hwnd)
        # Service cross-thread UIA requests immediately, even between draw deadlines.
        until = time.perf_counter()+.012
        while not done.is_set() and time.perf_counter() < until:
            win32event.MsgWaitForMultipleObjects([], False, 12, wc.QS_ALLINPUT)
            gui.PumpWaitingMessages()
    if gui.IsWindow(hwnd):
        gui.DestroyWindow(hwnd)
    if thread.ident:
        thread.join()
    if errors:
        raise errors[0]


if __name__ == '__main__':
    main()
