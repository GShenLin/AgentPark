"""Offline timing probe. Runs the real timeline and HUD queue on synthetic desktop I/O."""
from __future__ import annotations

import argparse
from itertools import pairwise
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import perf_counter, sleep
from types import SimpleNamespace

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.computer_use.action_inputs import ActionInputs
from src.computer_use.human_guard import HumanInterruptToken
from src.computer_use.overlay_hud import DesktopOverlayHud
from src.computer_use.realtime.feedback import distribution
from src.computer_use.service import ComputerUseService
from src.computer_use.timed_input import compile_timeline, play


def timeline(repeats):
    device = SimpleNamespace(check=lambda: None, relative=lambda dx,dy: None, key=lambda k,d: None)
    steps = [dict(action='hold_key', key='w', duration_ms=1010),
             dict(action='move_relative', dx=300, dy=-48, duration_ms=1000),
             dict(action='hold_key', key='space', at_ms=1010, duration_ms=70)]
    edges = compile_timeline(steps)
    intervals, errors, gaps = [], [], []
    for _ in range(repeats):
        times = []
        keys = {}
        with ActionInputs({'id': 1}, None).recording() as inputs:
            start = perf_counter()  # independent wall clock, including on older timeline implementations
            def record(edge, at_ms, held):
                ms = (perf_counter() - start)*1000
                errors.append(abs(ms - edge.at_ms))
                if edge.key is None:
                    times.append(ms)
                else:
                    keys[edge.key, edge.down] = ms
            play(edges, device, None, inputs.origin, record)
        gaps.append(keys['space', True] - keys['w', False])
        intervals.extend(b-a for a,b in pairwise(times))
    return dict(turn_interval_ms=distribution(intervals), intervals_above_25_ms=sum(x>25 for x in intervals),
                absolute_edge_error_ms=distribution(errors), keyup_to_next_down_ms=distribution(gaps))


def status_queue(repeats, delay_ms):
    times = []
    def command(payload):
        sleep(delay_ms/1000)
        return dict(ok=True, hud_visible=payload['visible'])

    window = dict(id=1, app='fixture', title='fixture', pid=17, process_started='now', is_foreground=True)
    device = SimpleNamespace(check=lambda: None, key=lambda *_: times.append(perf_counter()))
    service = ComputerUseService(SimpleNamespace(
        resolve=lambda w:w, rectangle=lambda w:(0,0,100,100), capture=lambda *_:Image.new('RGB',(100,100)),
        observe=lambda *_:{}, act=lambda *_:times.append(perf_counter()), timed_device=lambda *_:device))
    with TemporaryDirectory() as directory:
        host = SimpleNamespace(mailbox=Path(directory), command=command, close=lambda:None)
        hud = DesktopOverlayHud(host_factory=lambda:host)
        try:
            hud.start(HumanInterruptToken(), required=True)
            service.add_listener(hud)
            state = service.call('get_window_state','test',dict(window=window))
            for _ in range(repeats):
                steps = [dict(action=a,x=i,y=i) for i,a in enumerate(['move','click']*4)]
                state = service.call('act_sequence', 'test', dict(
                    window=window, observation_id=state['observation_id'], steps=steps, settle_mode='none'))
            gaps = distribution(1000*(b-a) for a,b in zip(times[::2],times[1::2]))
            times.clear()
            refresh = []
            for _ in range(repeats):
                state = service.call('get_window_state','test',dict(window=window))
                result = service.call('act_sequence','test',dict(
                    window=window, observation_id=state['observation_id'],
                    steps=[dict(action='hold_key',key='w',duration_ms=250)]))
                refresh.append(1000*(perf_counter()-times[-1]))
            return dict(simulated_hud_delay_ms=delay_ms, move_to_click_ms=gaps,
                        keyup_to_return_ms=distribution(refresh), settled_by=result['settled_by'])
        finally:
            service.remove_listener(hud)
            hud.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repeats', type=int, default=3)
    parser.add_argument('--hud-ms', type=int, default=60)
    args = parser.parse_args()
    if args.repeats < 1 or not 0 <= args.hud_ms <= 1000:
        parser.error('Choose at least one repeat and a HUD delay of 0–1000 ms.')
    print(json.dumps(dict(mode='synthetic_io', repeats=args.repeats, **timeline(args.repeats),
                          **status_queue(args.repeats, args.hud_ms)), indent=2))
