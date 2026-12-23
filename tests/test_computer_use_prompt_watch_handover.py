"""Desensitized offline regressions for PromptReader watch handover, region isolation, and unissued vs issued latches."""
from __future__ import annotations

from collections import deque
from dataclasses import replace
from threading import Condition, Event, Thread
from time import monotonic, perf_counter
from types import SimpleNamespace as NS

import pytest

from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.fast_actor.learning.tactics import Choice, TacticalActor
from src.computer_use.fast_actor.live import Decision
from src.computer_use.realtime.capture import Frame
from src.computer_use.realtime.directions import STANDARD
from src.computer_use.realtime.drive import Drive, DriveMatch
from src.computer_use.realtime.key_prompt import KeyHit, PromptReader, Watch, candidates
from src.computer_use.realtime.move_clock import GuardPlan, Move
from src.computer_use.realtime.policy import Box, Signal, Tuning
from src.computer_use.realtime.short_horizon import ShortHorizon
from src.computer_use.realtime.visual_pattern import Rectangle
from tests.test_computer_use_combat_intent_and_retirement import _make_attempt
from tests.test_computer_use_combat_observation import make_meter, meter_frame
from tests.test_computer_use_key_prompt import keycap
from tests.test_computer_use_live_cadence import scheduler_fixture

GUARD = GuardPlan(control='g', hold_ms=185, earliest_ms=320, latest_ms=120, interrupt=True)
CONTROLS = ['f', 'e', 'g', 'w']
CATALOG = {1: ['combat', 'f', 'press'], 2: ['combat', 'e', 'press']}


def _choice(keys: list[int], left: int, right: int, hold_ms: int) -> Choice:
    return Choice(
        experiment=None,
        interaction=dict(bindings=keys, region=dict(left=left, top=80, right=right, bottom=890), hold_ms=hold_ms),
        used_note=False,
        reason='offline',
        recall=[],
    )


def _run_handover(
    mode: str,
    multi: bool,
    *,
    second_hold_ms: int | None = None,
    retrigger_after_four_absent: bool = False,
) -> dict:
    """Run real Attempt.commit -> Episode.observe -> TacticalActor -> PromptReader -> ShortHorizon -> DriveScheduler."""
    keys = [2, 1] if multi else [1]
    next_keys = [1, 2] if mode == 'changed_set' else keys
    unshifted = mode in ('held', 'issued', 'no_new', 'changed_letter')
    near = mode in ('one_new', 'two_new', 'one_cold')
    hold2 = second_hold_ms if second_hold_ms is not None else (90 if mode == 'issued' else 145)
    first = _choice(keys, 40, 490, 90)
    second = _choice(next_keys, 40 if unshifted else (400 if near else 550), 490 if unshifted else 960, hold2)
    w1 = first.interaction.watch(CATALOG, 90)
    w2 = second.interaction.watch(CATALOG, 100)

    ep = Episode((320, 160), make_meter(), (), frozenset(), CONTROLS)
    ep.clock.moves[3] = Move.model_construct(number=3, name='swing', prefixes=[])
    sh = ep.short
    attempt = _make_attempt(STANDARD, CONTROLS, GUARD)
    attempt.episode = ep

    arrived, resume, sampled = Event(), Event(), Event()
    answers = deque([first, second])

    def respond(*args, **kw):
        if len(answers) == 1:
            arrived.set()
            assert resume.wait(6.0)
        return answers.popleft()

    class _SyncActor(TacticalActor):
        def tick(self, *args, **kw):
            super().tick(*args, **kw)
            sampled.set()

    advisor = NS(fast_note=None)
    labels = NS(context=lambda _: [['combat', k, 'press', 'mock', 'observed', None] for k in ('f', 'e')])
    ep.tactics = actor = _SyncActor(lambda: NS(structured_review=respond, close=lambda: None), 'offline', advisor, labels)

    writer, edges, _ = scheduler_fixture()
    writer.scope = NS(max_ms=None, area=Box(x=0, y=0, width=320, height=160), controls=CONTROLS)
    writer.origin = base = perf_counter()
    writer.short = sh
    engine = NS(condition=Condition(), cancel=Event(), latest_frame=None, signal=None, scheduler=writer, origin=base)
    detector = NS(viewport=lambda x: x, prompt_viewport=lambda x: x, panorama=NS(estimate=None))
    reader = Thread(target=ep.observe, args=(engine, detector), daemon=True)
    reader.start()
    f103_pending: list[int | None] = []
    near_checks: dict[int, tuple[list[str], list[str]]] = {}

    def commit(gen: int, at: int) -> None:
        drv = Drive(view='pan', keys=[])
        dec = Decision(kind='drive', drive=drv, summary='offline', guard=GUARD if gen == 2 else None)
        with engine.condition:
            attempt.current = replace(attempt.current, frame=at, captured=perf_counter())
            attempt.commit(dec, gen, None, drive=drv)
            writer.pending, writer.pending_source = (gen, drv), (at, sh.combat_active)

    def step(seq: int, ms: int, level: float | None, letter: str | None = None, x: int = 120) -> None:
        ts = base + ms / 1000
        writer.clock = lambda: ts
        sampled.clear()
        img = meter_frame(level)
        shown = keycap(letter, x) if letter else img
        detector.prompt_viewport = lambda px: shown
        if near and seq in (103, 104):
            near_checks[seq] = (
                sorted({s[0] for s in candidates(shown, w1)}),
                sorted({s[0] for s in candidates(shown, w2)}),
            )
        sig = Signal(
            revision=1, seq=seq, captured=ts, arrived=ts, since=base, streak=2, controls=(),
            match=DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=sh.generation, offset=None),
        )
        write_after = seq == 103 and mode != 'issued'
        with engine.condition:
            if not write_after:
                writer.tick(sig, 1, Tuning(), lambda: False)
            engine.latest_frame = Frame(seq=seq, captured=ts, arrived=ts, pixels=img)
            engine.signal = sig
            engine.condition.notify_all()
        assert sampled.wait(5.0), seq
        if seq == 100:
            assert arrived.wait(4.0)
        else:
            if seq == 101:
                resume.set()
            for th in actor.workers:
                th.join(4.0)
                assert not th.is_alive()
        assert ep.latest.sample.frame == seq
        if seq == 103:
            f103_pending.append(sh.prompt[0].watch.source_frame if sh.prompt else None)
        if write_after:
            with engine.condition:
                writer.tick(sig, 1, Tuning(), lambda: False)

    try:
        commit(1, 80)
        for n in range(90, 95):
            step(n, 1000 + 55 * (n - 90), 0.65)
        assert actor.watch == w1
        commit(2, 94)
        advisor.fast_note = NS(ready=monotonic(), started=monotonic(), source=94, cancel=Event(), text='review')
        step(100, 1275, 0.65)
        queued = mode not in ('same_tick', 'cold', 'one_new', 'two_new', 'one_cold')
        step(101, 1560, None, 'F' if queued else None)
        step(102, 1615, None, 'F' if (queued or mode == 'same_tick') else None)
        assert (sh.prompt is not None) is queued and edges == []
        old_at_103 = mode in ('held', 'issued', 'same_tick', 'one_new', 'two_new', 'changed_letter')
        step(103, 1670, 0.65, 'F' if old_at_103 else None)
        assert actor.watch == w2 and actor.events[-1]['status'] == 'armed'
        new_letter = 'E' if mode == 'changed_letter' else 'F'
        for n in range(104, 115):
            if retrigger_after_four_absent:
                show = n in (104, 105) or n >= 110
            elif near:
                show = n == 104 or (mode == 'two_new' and n == 105)
            elif mode == 'no_new':
                show = False
            elif mode == 'four_absent':
                show = n >= 107
            else:
                show = True
            x = 120 if unshifted else (151 if near else 250)
            step(n, 1670 + 55 * (n - 103), 0.65, new_letter if show else None, x)
        if near:
            assert near_checks[103][1] == [] and near_checks[104][1] == ['f']
        assert not answers and writer.visual.last_observation_loss == -1
        actual = [(t['actor_frame'], t['onset'], t['frame'], t['control']) for t in sh.history]
        return dict(actual=actual, edges=list(edges), f103_pending=f103_pending[-1])
    finally:
        resume.set()
        engine.cancel.set()
        with engine.condition:
            engine.condition.notify_all()
        reader.join(3.0)
        actor.close()
        assert not reader.is_alive()


@pytest.mark.parametrize('multi', [False, True])
@pytest.mark.parametrize('mode,expected', [
    ('one_new', []),
    ('one_cold', []),
    ('two_new', [(100, 104, 105, 'f')]),
    ('shifted', [(100, 104, 105, 'f')]),
    ('held', [(100, 104, 105, 'f')]),
    ('same_tick', [(100, 104, 105, 'f')]),
    ('cold', [(100, 104, 105, 'f')]),
    ('issued', [(90, 101, 102, 'f')]),
    ('changed_set', [(100, 104, 105, 'f')]),
    ('four_absent', [(100, 107, 108, 'f')]),
    ('no_new', []),
])
def test_watch_handover_isolates_prior_region_and_unissued_latches(multi: bool, mode: str, expected: list[tuple]):
    """New watch choice never inherits old-region single frame or unissued latch, while preserving issued anti-repeat."""
    res = _run_handover(mode, multi)
    assert res['f103_pending'] is None
    assert res['actual'] == expected
    assert res['edges'] == [(k, d) for *_, k in expected for d in (True, False)]


def test_multi_key_watch_handover_allows_alternate_letter_after_unissued_hit():
    """Multi-key watch switching displayed letter from F to E after unissued hit fires E cleanly."""
    res = _run_handover('changed_letter', True)
    assert res['f103_pending'] is None
    assert res['actual'] == [(100, 104, 105, 'e')]
    assert res['edges'] == [('e', True), ('e', False)]


@pytest.mark.parametrize('multi', [False, True])
@pytest.mark.parametrize('hold_ms', [90, 145])
def test_strict_paired_writer_first_vs_apply_first_with_identical_choices(multi: bool, hold_ms: int):
    """Identical choices differing only in F103 write-vs-apply order execute once under old watch or once under new."""
    issued = _run_handover('issued', multi, second_hold_ms=hold_ms)
    held = _run_handover('held', multi, second_hold_ms=hold_ms)
    assert issued['actual'] == [(90, 101, 102, 'f')] and issued['edges'] == [('f', True), ('f', False)]
    assert held['actual'] == [(100, 104, 105, 'f')] and held['edges'] == [('f', True), ('f', False)]


def test_issued_watch_handover_still_retriggers_after_four_absent_frames():
    """After an executed hit keeps anti-repeat across handover, 4 absent frames cleanly allow retrigger."""
    res = _run_handover('issued', False, retrigger_after_four_absent=True)
    assert res['actual'] == [(90, 101, 102, 'f'), (100, 110, 111, 'f')]
    assert res['edges'] == [('f', True), ('f', False), ('f', True), ('f', False)]


def test_prompt_reader_measured_marker_preserves_state_and_unrelated_pending_prompt_untouched():
    """Flipping Watch.measured keeps single-frame confirmation; unrelated pending prompt is not cleared."""
    reader, epoch = PromptReader(), Event()
    area1 = Rectangle(left=40, top=80, right=490, bottom=890)
    area2 = Rectangle(left=400, top=80, right=960, bottom=890)
    w_unmeasured = Watch('f', area1, 90, 90, measured=False)
    w_measured = replace(w_unmeasured, measured=True)
    assert w_unmeasured.choice_key() == w_measured.choice_key()

    # Single-frame confirmation survives measured=False -> measured=True without reset.
    assert reader.observe(keycap('F', 120), w_unmeasured, NS(frame=10, ms=100, policy=1), epoch) is None
    hit = reader.observe(keycap('F', 120), w_measured, NS(frame=11, ms=150, policy=1), epoch)
    assert hit is not None and hit.onset == 10

    # Replacing with a new region resets single-frame history directly in observe().
    reader2 = PromptReader()
    w_new = Watch('f', area2, 145, 100)
    assert reader2.observe(keycap('F', 120), w_unmeasured, NS(frame=103, ms=1670, policy=2), epoch) is None
    assert reader2.observe(keycap('F', 151), w_new, NS(frame=104, ms=1725, policy=2), epoch) is None
    hit2 = reader2.observe(keycap('F', 151), w_new, NS(frame=105, ms=1780, policy=2), epoch)
    assert hit2 is not None and hit2.onset == 104

    # Clearing pending prompt for w_unmeasured must not touch an unrelated queued hit for w_new.
    short = ShortHorizon(frozenset(), {'f'}, lambda *a: None)
    short.publish(1, None, allow_prompt=True)
    unrelated_hit = KeyHit(w_new, (168, 87), 0.9, 0.2, 104)
    assert short.offer_prompt(unrelated_hit, NS(frame=105, ms=1780, policy=1), 1.78, epoch) is True
    assert short.clear_pending_prompt_for_watch(w_unmeasured) is False
    assert short.prompt is not None and short.prompt[0] is unrelated_hit
