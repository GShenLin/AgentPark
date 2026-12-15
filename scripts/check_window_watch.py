"""Windows opt-in smoke test: sample only our own changing, non-activating test window."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import time
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.computer_use.runtime import get_service
from src.tool.base_tool import BaseTool
from src.tool.tool_tasks import tool_task_scope
from src.tool.tool_result_processing import process_tool_result_outcome


def check(hwnd, live, seconds):
    agent = SimpleNamespace(config={})
    tools = BaseTool(agent)
    tools.addTool('computer_use_tools')
    with tool_task_scope(agent):
        window = get_service().call('get_window', 'smoke', {'id': hwnd})['window']
        assert window['pid'] == os.getpid()
        question = 'Do the displayed digits change between samples?' if live else ''
        initial = tools.execute_tool_result('start_window_watch', dict(
            window=window, duration_sec=seconds, fps=8, question=question, review_interval_sec=2, max_reviews=1,
        ))
        if initial.status != 'running':
            raise RuntimeError(initial.model_output())
        task_id = initial.result['task_id']
        print('Observation started', task_id, flush=True)
        time.sleep(1.5)
        snapshot = tools.execute_tool('read_window_watch', {'task_id': task_id, 'limit': 4})
        processed = process_tool_result_outcome(snapshot)
        print('History:', [i['label'] for i in processed.images], flush=True)
        if len({img['base64'] for img in processed.images}) < 2:
            raise RuntimeError('Expected at least two different frames: ' + str(processed.cleaned_result)[:350])
        result = tools.execute_tool('wait_tool_task', {'task_id': task_id, 'wait_seconds': seconds+2})
        print('Final:', result, flush=True)
        report = json.loads(result)
        assert report['status'] == 'success' and report['reason'] == 'duration'
        if live:
            assert report['reviews'] and report['reviews'][0]['finding']


def main():
    import win32gui
    import win32con as wc
    from concurrent.futures import ThreadPoolExecutor

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live', action='store_true', help='Send synthetic test window samples to GPT_GSL once.')
    parser.add_argument('--seconds', type=int, default=15)
    args = parser.parse_args()
    hwnd = win32gui.CreateWindowEx(wc.WS_EX_NOACTIVATE, 'STATIC', 'AgentPark watch test',
                                   wc.WS_POPUP | wc.WS_BORDER | wc.SS_CENTER | wc.SS_CENTERIMAGE,
                                   80, 120, 380, 100, 0, 0, 0, None)
    try:
        win32gui.ShowWindow(hwnd, wc.SW_SHOWNOACTIVATE)
        with ThreadPoolExecutor(1) as executor:
            pending = executor.submit(check, hwnd, args.live, args.seconds)
            tick = 0
            while not pending.done():
                win32gui.PumpWaitingMessages()
                if tick % 10 == 0:
                    win32gui.SetWindowText(hwnd, f'AgentPark test   |   {tick:05d}')
                tick += 1
                time.sleep(.01)
            pending.result()
    finally:
        win32gui.DestroyWindow(hwnd)


if __name__ == '__main__':
    main()
