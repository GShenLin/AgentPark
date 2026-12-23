"""End-to-end Episode.observe() and LivePlan._review integration tests for verified terminal screens."""
from __future__ import annotations

from threading import Condition, Event, Thread
from time import perf_counter
from types import SimpleNamespace as NS

import numpy as np

from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.fast_actor.learning.tactics import TacticalActor
from src.computer_use.fast_actor.live import Decision
from src.computer_use.fast_actor.live_session import LivePlan
from src.computer_use.fast_actor.terminal_screen import build_terminal_screen
from src.computer_use.realtime.capture import Frame
from src.computer_use.realtime.drive import Drive, DriveMatch
from src.computer_use.realtime.key_prompt import KeyHit, Watch
from src.computer_use.realtime.policy import Box, Signal, Tuning
from src.computer_use.realtime.visual_pattern import Rectangle
from src.runtime_cancellation import CancellationRequested
from tests.test_computer_use_live_cadence import scheduler_fixture
from tests.test_computer_use_terminal_screen_watcher import encode_jpeg, structured_scene


def _sig(seq: int, ts: float, gen: int = 0) -> Signal:
    return Signal(
        revision=1, seq=seq, captured=ts, arrived=ts, since=1.0, streak=2,
        match=DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=gen, offset=None),
        controls=(),
    )


def test_episode_observe_integration_clears_unmeasured_tactical_watch_and_preserves_learning():
    """Real Episode.observe() orchestration retires stale unmeasured TacticalActor.watch before prompt dispatch."""
    gameplay = structured_scene(41)
    defeat = structured_scene(91)
    ref = build_terminal_screen(encode_jpeg(defeat), source_attempt=177)
    assert ref is not None

    ep = Episode((512, 288), None, (), frozenset(), ['d', 'w'], terminal_screens=(ref,))
    writer, edges, _ = scheduler_fixture()
    writer.scope = NS(max_ms=None, area=Box(x=0, y=0, width=512, height=288), controls=['d', 'w'])
    writer.short = ep.short
    base = perf_counter()
    writer.clock = perf_counter
    writer.origin = base

    bindings = NS(context=lambda allowed: [], tag='keep')
    actor = TacticalActor(None, 'offline', NS(fast_note=None), bindings)
    actor.armed_epoch = writer.control_epoch
    old_watch = Watch('d', Rectangle(left=120, top=80, right=900, bottom=890), 90, 90)
    actor.watch = old_watch
    actor.events.append(dict(frame=90, status='armed'))
    ep.tactics = actor
    prompt_visible = False
    ep.prompts.observe = lambda img, watch, sample, epoch: (
        KeyHit(watch, (10, 10), 0.95, 0.8, sample.frame) if (prompt_visible and watch is not None) else None
    )

    ep.short.publish(1, None, allow_prompt=True)
    writer.pending = (1, Drive(view='pan', keys=[]))
    writer.pending_source = (95, False)
    engine = NS(condition=Condition(), cancel=Event(), latest_frame=None, signal=None, scheduler=writer, origin=base)
    detector = NS(viewport=lambda p: p, prompt_viewport=lambda p: p, panorama=NS(estimate=None),
                  publish=lambda g, patch: None, record_motion=lambda *a, **kw: None)
    writer.detector = detector

    worker = Thread(target=lambda: ep.observe(engine, detector), daemon=True)
    worker.start()

    seq = 100

    def step(img: np.ndarray, gen: int = 1):
        nonlocal seq
        seq += 1
        now = perf_counter()
        frame = Frame(seq=seq, captured=now, arrived=now, pixels=img)
        sig = _sig(seq, now, gen)
        with engine.condition:
            engine.latest_frame, engine.signal = frame, sig
            writer.tick(sig, 1, Tuning(), lambda: False)
            engine.condition.notify_all()
        deadline = perf_counter() + 2.0
        while perf_counter() < deadline:
            with engine.condition:
                if ep.latest is not None and ep.latest.sample.frame >= seq:
                    return seq
            Event().wait(0.005)
        raise AssertionError('Episode.observe stalled')

    try:
        step(gameplay, gen=1)
        edges.clear()
        with engine.condition:
            ep.short.prompt = None
            actor.watch = old_watch
        t0 = perf_counter()
        while len(ep.terminal_matches) < 1 and perf_counter() < t0 + 2.0:
            Event().wait(0.045)
            step(defeat, gen=1)
        assert len(ep.terminal_matches) == 1
        assert actor.watch is None
        assert ep.short.prompt is None

        # Re-enable prompt on gen2 and make the icon appear: old watch stays gone, zero press!
        prompt_visible = True
        with engine.condition:
            ep.short.publish(2, None, allow_prompt=True)
            writer.pending = (2, Drive(view='pan', keys=[]))
            writer.pending_source = (seq + 1, False)
        Event().wait(0.045)
        step(defeat, gen=2)
        Event().wait(0.045)
        step(defeat, gen=2)
        assert ('d', True) not in edges
        assert actor.bindings.tag == 'keep' and len(actor.events) == 1

        # Fresh post-terminal watch (source_frame >= last_terminal_view) fires cleanly in Episode.observe()!
        fresh_watch = Watch('d', Rectangle(left=120, top=80, right=900, bottom=890), 90, seq + 1)
        with engine.condition:
            actor.watch = fresh_watch
        Event().wait(0.045)
        step(defeat, gen=2)
        Event().wait(0.045)
        step(defeat, gen=2)
        assert ('d', True) in edges
    finally:
        engine.cancel.set()
        with engine.condition:
            engine.condition.notify_all()
        worker.join(timeout=2.0)
        assert not worker.is_alive()


def test_end_to_end_live_plan_and_episode_observe_non_combat_invalidation_recovery_and_repeat():
    """End-to-end LivePlan._review + Episode.observe(): cancels stale w+space, runs lock-free, recovers, repeats."""
    gameplay = structured_scene(31)
    defeat = structured_scene(88)
    black = np.zeros_like(defeat)
    ref = build_terminal_screen(encode_jpeg(defeat), source_attempt=177)
    assert ref is not None

    ep = Episode((512, 288), None, (), frozenset(), ['w', 'a', 's', 'd', 'space', 'e'], terminal_screens=(ref,))
    writer, edges, _ = scheduler_fixture()
    writer.scope = NS(max_ms=None, area=Box(x=0, y=0, width=512, height=288), controls=['w', 'a', 's', 'd', 'space', 'e'])
    writer.short = ep.short
    base = perf_counter()
    writer.clock = perf_counter
    writer.origin = base

    engine = NS(
        condition=Condition(), cancel=Event(), awaiting_foreground=False,
        latest_frame=None, signal=None, scheduler=writer, origin=base,
    )
    detector = NS(
        generation=0, panorama=NS(estimate=None),
        viewport=lambda p: p, prompt_viewport=lambda p: p,
        prepare=lambda frame, drive, catalog=None: drive,
        record_motion=lambda *a, **kw: None,
    )
    detector.publish = lambda gen, patch: setattr(detector, 'generation', gen)
    writer.detector = detector
    view = NS(scope=writer.scope, live_image=lambda frame: (f'f{frame.seq}', 'image/jpeg', 'AAAA'))

    lock_held_during_observe: list[bool] = []
    orig_observe = ep.terminal_screens.observe

    def _checked_observe(*args, **kwargs):
        lock_held_during_observe.append(bool(engine.condition._is_owned()))
        return orig_observe(*args, **kwargs)

    ep.terminal_screens.observe = _checked_observe

    review2_started, release_review2 = Event(), Event()
    review4_started, release_review4 = Event(), Event()
    seen_prompts: list[str] = []
    cancel_states: list[tuple[int, bool]] = []

    def decide_live(*, prompt_text, images, controls, cancel, **kwargs):
        seen_prompts.append(prompt_text)
        call_no = len(seen_prompts)
        if call_no == 1:
            return Decision(kind='drive', summary='corridor step',
                            drive=Drive(view='pan', keys=['d'], keys_ms=80, review_ms=10))
        if call_no == 2:
            review2_started.set()
            assert release_review2.wait(timeout=4.0)
            cancel_states.append((2, cancel.is_set()))
            return Decision(kind='drive', summary='stale w+space',
                            drive=Drive(view='pan', keys=['w', 'space'], keys_ms=350))
        if call_no == 3:
            return Decision(kind='drive', summary='fresh post-terminal retry key e',
                            drive=Drive(view='pan', keys=['e'], keys_ms=80, review_ms=10))
        if call_no == 4:
            review4_started.set()
            assert release_review4.wait(timeout=4.0)
            cancel_states.append((4, cancel.is_set()))
            return Decision(kind='drive', summary='second stale w+space',
                            drive=Drive(view='pan', keys=['w', 'space'], keys_ms=350))
        return Decision(kind='blocked', summary='fresh post-second-terminal review')

    plan = LivePlan(view, NS(decide_live=decide_live), 'cross corridor', [], budget=8, trace=[], hud=None)

    def run_review():
        try:
            plan._review(engine, detector)
        except CancellationRequested:
            if not engine.cancel.is_set():
                raise

    ep_worker = Thread(target=lambda: ep.observe(engine, detector), daemon=True)
    rev_worker = Thread(target=run_review, daemon=True)
    ep_worker.start()
    rev_worker.start()

    seq = 100

    def push_and_sample(img: np.ndarray, *, wait_sample: bool = True):
        nonlocal seq
        seq += 1
        now = perf_counter()
        frame = Frame(seq=seq, captured=now, arrived=now, pixels=img)
        sig = _sig(seq, now, detector.generation)
        with engine.condition:
            engine.latest_frame, engine.signal = frame, sig
            writer.tick(sig, 1, Tuning(), lambda: False)
            engine.condition.notify_all()
        if wait_sample:
            deadline = perf_counter() + 2.0
            while perf_counter() < deadline:
                with engine.condition:
                    if ep.latest is not None and ep.latest.sample.frame >= seq:
                        return seq
                Event().wait(0.005)
        return seq

    try:
        deadline = perf_counter() + 3.0
        while not review2_started.is_set() and perf_counter() < deadline:
            push_and_sample(gameplay)
            Event().wait(0.045)
        assert review2_started.is_set() and ('d', True) in edges

        t0 = perf_counter()
        while len(ep.terminal_matches) < 1 and perf_counter() < t0 + 2.0:
            Event().wait(0.045)
            push_and_sample(defeat)
        assert len(ep.terminal_matches) == 1 and ep.terminal_screens.is_active is True
        release_review2.set()

        # Black frames while latched MUST NOT unlatch; fresh review #3 presses 'e' cleanly!
        for _ in range(3):
            Event().wait(0.045)
            push_and_sample(black)
        assert ep.terminal_screens.is_active is True
        deadline = perf_counter() + 3.0
        while ('e', True) not in edges and perf_counter() < deadline:
            Event().wait(0.045)
            push_and_sample(defeat)
        assert ('e', True) in edges and len(ep.terminal_matches) == 1

        # Genuine gameplay unlatches watcher -> review #4 starts -> 2nd terminal invalidates review #4!
        deadline = perf_counter() + 3.0
        while (ep.terminal_screens.is_active or not review4_started.is_set()) and perf_counter() < deadline:
            Event().wait(0.045)
            push_and_sample(gameplay)
        assert ep.terminal_screens.is_active is False and review4_started.is_set()

        t2 = perf_counter()
        while len(ep.terminal_matches) < 3 and perf_counter() < t2 + 2.0:
            Event().wait(0.045)
            push_and_sample(defeat)
        release_review4.set()

        deadline = perf_counter() + 3.0
        while rev_worker.is_alive() and perf_counter() < deadline:
            Event().wait(0.045)
            push_and_sample(defeat, wait_sample=False)

        assert not rev_worker.is_alive() and plan.status == 'blocked'
        assert cancel_states == [(2, True), (4, True)]
        assert writer.reviews_discarded >= 2
        assert ('w', True) not in edges and ('space', True) not in edges and ('e', True) in edges
        assert any('superseded by prior_terminal_view' in line for line in plan.trace)
        assert lock_held_during_observe and all(held is False for held in lock_held_during_observe)
        assert [m['transition'] for m in ep.stats()['terminal_matches']] == ['entered', 'exited', 'entered']
    finally:
        engine.cancel.set()
        release_review2.set()
        release_review4.set()
        with engine.condition:
            engine.condition.notify_all()
        rev_worker.join(timeout=2.0)
        ep_worker.join(timeout=2.0)
        assert not rev_worker.is_alive() and not ep_worker.is_alive()
