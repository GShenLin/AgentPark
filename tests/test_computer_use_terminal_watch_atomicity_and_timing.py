"""Portable offline regressions for terminal-watch state atomicity, late-loss control isolation, and commit timing.

Zero .runtime or hardware dependency; covers focus/pause/epoch/short-pause races in both entry and exit
directions, non-emitting prelude/silent-latch/clear leak prevention, real-meter late loss isolation, and
same-clock capture/ready/commit observability through local_timing.
"""
from __future__ import annotations

from threading import Condition, Event, Thread, current_thread
from time import perf_counter
from types import SimpleNamespace as NS

import pytest

from src.computer_use.fast_actor.learning.receipt import local_timing
from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.fast_actor.terminal_screen import build_terminal_screen
from src.computer_use.realtime.capture import Frame
from src.computer_use.realtime.drive import Drive
from src.computer_use.realtime.move_clock import GuardPlan
from src.computer_use.realtime.policy import Tuning
from tests.test_computer_use_combat_observation import make_meter, meter_frame
from tests.test_computer_use_terminal_screen_watcher import encode_jpeg, structured_scene
from tests.test_computer_use_terminal_watch_decoupling import _sig, _watch_env


class _Handshake(Condition):
    def __init__(self) -> None:
        super().__init__()
        self.parked = Event()

    def wait(self, *args, **kwargs):
        self.parked.set()
        return super().wait(*args, **kwargs)


class _Paired(Condition):
    def __init__(self) -> None:
        super().__init__()
        self.parked = {name: Event() for name in ('watch', 'slow')}

    def wait(self, *args, **kwargs):
        self.parked[current_thread().name].set()
        return super().wait(*args, **kwargs)


@pytest.mark.parametrize('exiting', [False, True])
@pytest.mark.parametrize(
    'case',
    ['clean', 'newer_valid_frame', 'repeat', 'focus', 'focus_returned', 'pause', 'change_epoch', 'short_pause_between'],
)
def test_terminal_watch_atomicity_across_focus_pause_epoch_and_short_pause(exiting: bool, case: str):
    """Invalidated vision computations never mutate watcher latch/streak or commit stale events; fresh segments recover."""
    play, end = structured_scene(31), structured_scene(94)
    ep, w, _, eng, d, orig = _watch_env(end)
    if exiting:
        play, end = end, play
    hold_at = 6 if exiting else 4
    eng.condition = cv = _Handshake()
    eng.valid_from, eng.pause_token = orig, NS(is_paused=False)

    entered, resume = Event(), Event()
    calls, fail = [], []

    def viewport(img):
        assert not cv._is_owned()
        calls.append(eng.latest_frame.seq)
        if len(calls) == hold_at and case not in ('clean', 'short_pause_between', 'repeat'):
            entered.set()
            assert resume.wait(6.0)
        return img

    d.viewport = viewport

    def run():
        try:
            ep.observe_terminal_screens(eng, d)
        except BaseException as exc:  # pragma: no cover
            fail.append(repr(exc))
            cv.parked.set()

    worker = Thread(target=run, daemon=True)
    worker.start()
    assert cv.parked.wait(6.0)

    def send(seq: int, ms: int, img, wait: bool = True):
        s = seq + (10 if exiting else 0)
        ts = orig + ms / 1000.0
        with cv:
            cv.parked.clear()
            w.clock = lambda t=ts: t
            eng.latest_frame, eng.signal = Frame(seq=s, captured=ts, arrived=ts, pixels=img), _sig(s, ts, 2)
            cv.notify_all()
        if wait:
            assert cv.parked.wait(6.0) and not fail, (seq, case, fail)

    try:
        if exiting:
            send(-2, 880, play)
            send(-1, 940, play)
        send(1, 1000, play)
        if exiting:
            assert ep.terminal_screens.is_active is True and not ep.terminal_matches
        w.pending, w.pending_source = (2, Drive(view='pan', keys=['w'], review_ms=1000)), (11 if exiting else 1, False)
        send(2, 1050, end)
        send(3, 1105, end)

        if case == 'clean':
            send(4, 1160, end)
        elif case == 'repeat':
            send(3, 1160, end)
        elif case == 'short_pause_between':
            with cv:
                eng.signal = None
                eng.pause_token.is_paused = True
                w.suspend(orig + 1.115)
                eng.pause_token.is_paused = False
                eng.valid_from = orig + 1.135
                ts = orig + 1.160
                w.clock = lambda t=ts: t
                w.tick(_sig(4, ts, 1), 1, Tuning(), lambda: False)
            send(4, 1160, end)
        else:
            send(4, 1160, end, wait=False)
            assert entered.wait(6.0), fail
            with cv:
                if case == 'change_epoch':
                    w.control_epoch.set()
                    w.control_epoch = Event()
                elif case in ('focus', 'focus_returned'):
                    eng.awaiting_foreground, eng.foreground_waits, eng.signal = True, eng.foreground_waits + 1, None
                    w.suspend(orig + 1.165)
                    if case == 'focus_returned':
                        eng.awaiting_foreground, eng.valid_from, w.paused_at = False, orig + 1.170, None
                elif case == 'pause':
                    eng.pause_token.is_paused, eng.signal = True, None
                    w.suspend(orig + 1.165)
                elif case == 'newer_valid_frame':
                    ts, seq5 = orig + 1.170, (15 if exiting else 5)
                    eng.latest_frame, eng.signal = Frame(seq=seq5, captured=ts, arrived=ts, pixels=end), _sig(seq5, ts, 2)
                resume.set()
                cv.notify_all()
            assert cv.parked.wait(6.0), fail

        before = ([r['frame'] for r in ep.terminal_matches], ep.terminal_screens.is_active, list(w.pending[1].keys))
        with cv:
            eng.awaiting_foreground = eng.pause_token.is_paused = False
            w.paused_at = None
            if case in ('pause', 'focus'):
                eng.valid_from = orig + 1.180
            cv.notify_all()
        for seq, ms in ((6, 1220), (7, 1275), (8, 1330)):
            send(seq, ms, end)

        after = ([r['frame'] for r in ep.terminal_matches], ep.terminal_screens.is_active, list(w.pending[1].keys))
        assert not fail, fail
        turn, final = (14, 18) if exiting else (4, 8)
        if case in ('clean', 'newer_valid_frame'):
            assert before[0] == [turn] and after[0] == [turn] and before[2] == []
        elif case == 'repeat':
            assert before[0] == [] and len(calls) == len(set(calls)) and len(after[0]) == 1
        else:
            expected = ([final - 1], [final]) if case == 'short_pause_between' else ([final],)
            assert before == ([], exiting, ['w']) and after[0] in expected and after[1] is (not exiting) and after[2] == []
    finally:
        resume.set()
        with cv:
            eng.cancel.set()
            cv.notify_all()
        worker.join(6.0)
        assert not worker.is_alive()


def test_invalidated_non_emitting_prelude_silent_latch_and_clear_streak_do_not_leak():
    """Invalidated frames that return no event must not leak _saw_non_terminal, start_on_term _latched, or _clear_frames."""
    play, end = structured_scene(33), structured_scene(96)
    ep, w, _, eng, d, orig = _watch_env(end)
    eng.condition = cv = _Handshake()
    eng.valid_from, eng.pause_token = orig, NS(is_paused=False)
    entered, resume, gate_seq = Event(), Event(), [1]

    def viewport(img):
        if eng.latest_frame.seq == gate_seq[0]:
            entered.set()
            assert resume.wait(6.0)
        return img

    d.viewport = viewport
    worker = Thread(target=ep.observe_terminal_screens, args=(eng, d), daemon=True)
    worker.start()
    assert cv.parked.wait(6.0)

    def send(seq: int, ms: int, img, wait: bool = True):
        ts = orig + ms / 1000.0
        with cv:
            cv.parked.clear()
            eng.latest_frame, eng.signal = Frame(seq=seq, captured=ts, arrived=ts, pixels=img), _sig(seq, ts, 2)
            cv.notify_all()
        if wait:
            assert cv.parked.wait(6.0)

    try:
        send(1, 1000, play, wait=False)
        assert entered.wait(6.0)
        with cv:
            w.control_epoch.set()
            w.control_epoch = Event()
            resume.set()
            cv.notify_all()
        assert cv.parked.wait(6.0) and ep.terminal_screens._saw_non_terminal is False

        gate_seq[0] = 4
        entered.clear(); resume.clear()
        send(2, 1060, end); send(3, 1120, end); send(4, 1180, end, wait=False)
        assert entered.wait(6.0)
        with cv:
            eng.pause_token.is_paused = True
            w.suspend(orig + 1.185)
            resume.set()
            cv.notify_all()
        assert cv.parked.wait(6.0) and ep.terminal_screens.is_active is False and ep.terminal_screens._match_frames == 0

        with cv:
            eng.pause_token.is_paused, w.paused_at, eng.valid_from = False, None, orig + 1.200
            cv.notify_all()
        gate_seq[0] = 8
        entered.clear(); resume.clear()
        for seq, ms in ((5, 1240), (6, 1300), (7, 1360)):
            send(seq, ms, end)
        assert ep.terminal_screens.is_active is True and not ep.terminal_matches
        send(8, 1420, play, wait=False)
        assert entered.wait(6.0)
        with cv:
            eng.foreground_waits += 1
            eng.valid_from = orig + 1.425
            resume.set()
            cv.notify_all()
        assert cv.parked.wait(6.0) and ep.terminal_screens.is_active is True and ep.terminal_screens._clear_frames == 0
    finally:
        resume.set()
        with cv:
            eng.cancel.set()
            cv.notify_all()
        worker.join(6.0)
        assert not worker.is_alive()


@pytest.mark.parametrize('terminal,newer_review,standby', [(True, True, True), (True, True, False), (False, False, True)])
def test_late_confirmed_loss_preserves_learning_without_reawakening_post_terminal_control(
    terminal: bool, newer_review: bool, standby: bool,
):
    """Late F104 damage (onset F103) keeps loss/submit evidence while never cancelling F107 review or waking combat."""
    play, end = structured_scene(36, (160, 320)), structured_scene(78, (160, 320))
    _, w, _, eng, d, _ = _watch_env(end)
    orig = perf_counter() - 3.0
    w.origin = eng.valid_from = eng.origin = orig
    eng.condition = cv = _Paired()
    ref = build_terminal_screen(encode_jpeg(end), source_attempt=1)
    assert ref is not None
    ep = Episode((320, 160), make_meter(), (), frozenset(), ['w', 'mouse_right'], terminal_screens=(ref,))
    ep._terminal_watcher_dedicated = True
    guard = GuardPlan(control='mouse_right', hold_ms=100, earliest_ms=220, latest_ms=50)
    w.short = ep.short
    ep.short.publish(1, None, guard=guard if terminal else None)
    if standby:
        ep.short.standby_guard = guard
    w.pending, w.pending_source = (1, Drive(view='pan', keys=[])), (98, False)

    done, release, seen, stop = Event(), Event(), Event(), Event()
    submitted: list[int] = []
    raw_sample = ep.sample

    def delayed(seq, *args, **kwargs):
        state = raw_sample(seq, *args, **kwargs)
        if seq == 104:
            assert state.sample.loss is not None and state.sample.loss.frame == 103
            seen.set()
            assert release.wait(10.0)
        return state

    def learn(loss, *args, **kwargs):
        submitted.append(loss.frame)
        done.set()
        assert stop.wait(10.0)

    ep.sample, ep.damage.submit = delayed, learn
    pool = [Thread(name=n, target=fn, args=(eng, d), daemon=True) for n, fn in (('watch', ep.observe_terminal_screens), ('slow', ep.observe))]

    def push(seq: int, img):
        t = orig + 1.0 + (seq - 100) * 0.055
        with cv:
            for ev in cv.parked.values():
                ev.clear()
            w.clock = lambda now=t: now
            eng.signal = _sig(seq, t, 1)
            eng.latest_frame = Frame(seq=seq, arrived=t, captured=t, pixels=img)
            if seq == 100:
                w.tick(eng.signal, 1, Tuning(), lambda: False)
            cv.notify_all()
        assert cv.parked['watch'].wait(6.0)
        if seq < 104:
            assert cv.parked['slow'].wait(6.0)

    try:
        for t in pool:
            t.start()
        for ev in cv.parked.values():
            assert ev.wait(6.0)
        push(100, play)
        for seq, lev in enumerate((0.9, 0.9, 0.6, 0.6), 101):
            push(seq, meter_frame(lev))
        assert seen.wait(6.0)
        for seq in (105, 106, 107):
            push(seq, end if terminal else play)
        with cv:
            assert w.visual.last_terminal_view == (107 if terminal else -1)
            w.visual.acknowledge()
            review = w.visual.begin_review(107 if newer_review else 102)
        release.set()
        assert done.wait(6.0)
        with cv:
            assert submitted == [103] and [r.frame for r in ep.losses] == [103]
            if terminal:
                assert not review.is_set() and not ep.short.allow_prompt
                assert not ep.short.combat_active and ep.short.guard is None
            else:
                assert review.is_set() and ep.short.combat_active
                assert ep.short.guard is not None and ep.short.guard.control == 'mouse_right'
    finally:
        with cv:
            eng.cancel.set()
            stop.set()
            release.set()
            cv.notify_all()
        for t in pool:
            t.join(6.0)
            assert not t.is_alive()


def test_terminal_watch_commit_timing_and_local_timing_retention_with_zero_noref_overhead():
    """Bounded terminal_matches record same-clock ready/commit latencies and survive local_timing filtering."""
    play, terminal = structured_scene(16), structured_scene(72)
    ep, w, _, eng, d, _ = _watch_env(terminal)
    eng.condition = cv = _Handshake()
    entered, release, ready_hit = Event(), Event(), Event()
    orig_vp, orig_rec = d.viewport, ep.terminal_watch_stats.record

    def viewport(pixels):
        assert not cv._is_owned()
        if eng.latest_frame.seq == 4:
            entered.set()
            assert release.wait(6.0)
        return orig_vp(pixels)

    def save(**kw):
        orig_rec(**kw)
        if eng.latest_frame.seq == 4:
            ready_hit.set()

    d.viewport, ep.terminal_watch_stats.record = viewport, save
    w.pending, w.pending_source = (2, Drive(view='pan', keys=['w'])), (1, False)
    worker = Thread(target=ep.observe_terminal_screens, args=(eng, d), daemon=True)
    worker.start()
    try:
        assert cv.parked.wait(6.0)
        for seq in (1, 2, 3, 4):
            if seq > 1:
                Event().wait(0.055)
            with cv:
                cv.parked.clear()
                ts = perf_counter()
                eng.signal, eng.latest_frame = _sig(seq, ts, 2), Frame(seq=seq, pixels=play if seq == 1 else terminal, arrived=ts, captured=ts)
                cv.notify_all()
            if seq != 4:
                assert cv.parked.wait(6.0)
            else:
                assert entered.wait(6.0)
                with cv:
                    release.set(); assert ready_hit.wait(6.0); Event().wait(0.08)
                assert cv.parked.wait(6.0)
        assert len(ep.terminal_matches) == 1 and w.pending[1].keys == []
        ev = ep.terminal_matches[0]
        assert ev['ready_ms'] >= ev['ms'] and ev['committed_ms'] >= ev['ready_ms']
        assert ev['ready_to_commit_ms'] >= 65.0 and ev['capture_to_commit_ms'] >= ev['capture_to_ready_ms'] + 65.0
        st = ep.stats()
        assert 'ready_to_commit_ms_p50_p95' in st['terminal_watch'] and 'capture_to_commit_ms_p50_p95' in st['terminal_watch']
        kept = local_timing({'perception': st})
        assert 'terminal_matches' in kept and 'terminal_watch' in kept and kept['terminal_matches'][0]['committed_ms'] == ev['committed_ms']
    finally:
        release.set()
        with cv:
            eng.cancel.set(); cv.notify_all()
        worker.join(6.0); assert not worker.is_alive()

    empty_ep = Episode((512, 288), None, (), frozenset(), ['w'], terminal_screens=())
    empty_timing = local_timing({'perception': empty_ep.stats()})
    assert 'terminal_watch' not in empty_timing and empty_timing['terminal_matches'] == []
