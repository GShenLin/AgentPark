"""Offline regressions for follow-up scheduling eligibility (gauge/interception) and cooperative transfer ownership."""
from __future__ import annotations

import json
from types import SimpleNamespace as NS

import pytest

from src.computer_use.contracts import ControlBusy
from src.computer_use.fast_actor.learning.frame_trace import EpisodeFrameTraceRecorder
from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.realtime.action_space import ActionChunk
from src.computer_use.realtime.color_cues import ColorCue, CueEdge
from src.computer_use.realtime.cooperation import CooperativePlay
from src.computer_use.realtime.drive import DriveScheduler
from src.computer_use.realtime.drive_contracts import Drive, DriveMatch
from src.computer_use.realtime.gauge import GaugeReading, GaugeTrigger, NoDepletionResponse
from src.computer_use.realtime.interception import Intercept
from src.computer_use.realtime.policy import Box, Signal, Tuning
from src.computer_use.realtime.trajectory import Motion, Movement

REGION = Box(x=0, y=0, width=24, height=24)


def _make_run(*, coop: bool = False, trace_dir=None):
    physical: list[tuple[int, str, bool]] = []
    transfers: list[tuple[int, str]] = []
    player_held: set[str] = set()
    busy_keys: set[str] = set()
    clock = [0.0]
    controls = ('q', 'e', 'f', 'k', 'mouse_left', 'mouse_right')

    def send_edge(key: str, down: bool) -> None:
        if down and key in busy_keys:
            raise ControlBusy(f'{key} busy')
        physical.append((round(clock[0] * 1000), key, down))

    device = NS(
        verify_reflex=lambda *args: True,
        check=lambda: None,
        reflex_edge=send_edge,
        relinquish_reflex=lambda key: transfers.append((round(clock[0] * 1000), key)),
    )
    inputs = NS(
        dispatched=lambda *args: None,
        relinquish=lambda *args: None,
        player=NS(shared_state=lambda: (0, frozenset(player_held))) if coop else None,
    )
    scope = NS(max_ms=None, area=Box(x=0, y=0, width=1280, height=720), controls=list(controls))
    episode = Episode((1280, 720), None, (), frozenset(), set(controls))
    recorder = None
    if trace_dir is not None:
        recorder = EpisodeFrameTraceRecorder(trace_dir, label='followup', viewport=(1280, 720))
        episode.attach_trace(recorder)
    writer = DriveScheduler(device, inputs, 0.0, scope, clock=lambda: clock[0], short=episode.short)
    if coop and writer.partner is None:
        writer.partner = CooperativePlay(inputs, controls)

    gen = [0]

    def publish(drive: Drive, *, on_loss=None, intercept=None) -> int:
        drive.authorize(scope)
        gen[0] += 1
        episode.short.publish(gen[0], None, on_loss=on_loss, intercept=intercept, captured_ms=round(clock[0] * 1000))
        writer.pending = gen[0], drive
        return gen[0]

    def tick(ms: int, *, generation: int | None = None, meter: bool = False, cue: int | None = None) -> None:
        clock[0] = ms / 1000.0
        reading = GaugeReading(0.95, True, 1.0, 0.95) if meter else None
        match = DriveMatch(
            score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0,
            generation=gen[0] if generation is None else generation,
            offset=None, gauge=reading, cue_edges=() if cue is None else (CueEdge(cue),),
        )
        signal = Signal(revision=1, seq=ms, captured=clock[0], arrived=clock[0],
                        since=1.0, streak=2, match=match, controls=())
        writer.tick(signal, 1, Tuning(), lambda: False)
        assert writer.stop_reason is None

    return NS(
        writer=writer, episode=episode, short=episode.short, recorder=recorder,
        physical=physical, transfers=transfers, player=player_held, busy_keys=busy_keys,
        publish=publish, tick=tick,
    )


def _trace_edges(recorder: EpisodeFrameTraceRecorder) -> list[dict]:
    recorder.close(reason='test')
    assert recorder.dir is not None
    return [json.loads(line) for line in (recorder.dir / 'inputs.jsonl').read_text(encoding='utf-8').splitlines()]


@pytest.mark.parametrize(
    ('with_button', 'delay', 'expected_origin', 'expected_physical'),
    [
        (
            True, 1200, 'button',
            [(1000, 'q', True), (1100, 'q', False), (1200, 'mouse_left', True), (1270, 'mouse_left', False),
             (1500, 'mouse_left', True), (1510, 'f', True), (1570, 'mouse_left', False), (1600, 'f', False)],
        ),
        (
            True, 0, 'shared',
            [(1000, 'q', True), (1100, 'q', False), (1200, 'mouse_left', True), (1270, 'mouse_left', False),
             (1500, 'mouse_left', True), (1510, 'f', True), (1570, 'mouse_left', False), (1600, 'f', False)],
        ),
        (
            False, 0, 'chunk',
            [(1000, 'q', True), (1100, 'q', False), (1200, 'mouse_left', True), (1270, 'mouse_left', False),
             (1500, 'mouse_left', True), (1510, 'mouse_left', False), (1510, 'f', True), (1600, 'f', False)],
        ),
    ],
)
def test_gauge_no_depletion_preserves_non_reflex_scheduling_and_exact_edge_origins(
    with_button: bool, delay: int, expected_origin: str, expected_physical: list[tuple[int, str, bool]],
):
    h = _make_run()
    trigger = GaugeTrigger(region=REGION, depletion_step=0.02, release_on_loss_ms=100,
                           action=dict(steps=[dict(control='q', duration_ms=60)]))
    h.publish(Drive(view='pan', keys=[], on_gauge=trigger))
    h.tick(1000, meter=True)
    h.tick(1100, meter=True)
    rule = NoDepletionResponse(control='mouse_left', min_presses=2, after_ms=290,
                               action=dict(steps=[dict(control='f', duration_ms=90)]))
    h.publish(Drive(
        view='pan', keys=[], button='mouse_left' if with_button else None,
        hold_ms=70, interval_ms=300, on_no_depletion=rule,
        chunk=dict(steps=[dict(control='mouse_left', at_ms=delay, duration_ms=70, count=2, every_ms=300)]),
    ))
    for ms in range(1200, 1730, 10):
        h.tick(ms, meter=True)

    assert h.physical == expected_physical
    assert len(h.writer.reactions.no_drop_events) == 1
    assert h.writer.reactions.no_drop_events[0]['presses'] == {'f': 1}
    mouse_edges = [e for e in h.episode.edges if e.key == 'mouse_left']
    assert len(mouse_edges) == 4
    assert all(e.origin == expected_origin and e.prediction_frame is None for e in mouse_edges)


def _run_interception(*, shared: bool, held: bool = False, blocked: bool = False,
                      preempt: bool = False, trace_dir=None):
    h = _make_run(coop=blocked, trace_dir=trace_dir)
    if blocked:
        h.player.add('q')
    plan = Intercept(
        x=0.5, y=0.5, radius=0.1, lead_ms=250,
        response=dict(steps=[dict(control='q', duration_ms=80)], preempt_movement=preempt),
        after_clear=dict(steps=[dict(control='e', duration_ms=80)]),
    )
    pause = ColorCue(region=REGION, hue=40, rise=0.2, control='k', hold_ms=60)
    h.publish(Drive(view='pan', keys=['q'] if shared else [], cues=[pause]), intercept=plan)
    h.tick(1000, cue=None if held else 0)

    def observe(ms: int, x: float | None = None) -> None:
        tracks = () if x is None else (Movement(1, ms - 950, x, 0.5, 1.0, 0.0, 8, 1.0),)
        sample = NS(frame=ms, ms=ms, policy=1, loss=None, level=1.0, motion=Motion((0.0, 0.0, 1.0), tracks))
        h.short.observe_motion(sample, ms / 1000.0, h.writer.control_epoch, metered=True)

    observe(1000, 0.18)
    observe(1050, 0.23)
    h.tick(1070)
    h.tick(1160)
    observe(1170)
    h.tick(1180)
    observe(1210)
    h.tick(1220)
    h.tick(1320)
    h.writer.release()
    return h


def test_interception_shared_dispatch_preserves_after_clear_and_strict_controls(tmp_path):
    # 1) Shared press triggers authorized after_clear while keeping independent presses empty and origin='shared'.
    h_sh = _run_interception(shared=True, trace_dir=tmp_path / 'shared')
    assert h_sh.physical == [
        (1000, 'k', True), (1070, 'k', False),
        (1070, 'q', True), (1220, 'e', True), (1320, 'e', False), (1320, 'q', False),
    ]
    assert [t['reason'] for t in h_sh.short.history] == ['intercept', 'after_clear']
    intercept_ev, follow_ev = h_sh.short.history[0], h_sh.short.history[1]
    assert intercept_ev['presses'] == {} and 'first_press_delay_ms' not in intercept_ev
    assert follow_ev['presses'] == {'e': 1}
    q_edges = [e for e in h_sh.episode.edges if e.key == 'q']
    assert [(e.ms, e.down, e.origin, e.prediction_frame) for e in q_edges] == [
        (1070, True, 'shared', None), (1320, False, 'shared', None),
    ]
    rows = _trace_edges(h_sh.recorder)
    assert all(r['origin'] == 'shared' and r['prediction_frame'] is None and r['trial'] is None
               for r in rows if r['key'] == 'q')
    assert all(r['origin'] == 'reflex:after_clear' and r['trial']['reason'] == 'after_clear'
               for r in rows if r['key'] == 'e')

    # 2) Exclusive & preempting controls dispatch after_clear with exclusive presses={'q': 1}.
    h_ex = _run_interception(shared=False)
    assert h_ex.physical == [
        (1000, 'k', True), (1070, 'k', False), (1070, 'q', True), (1160, 'q', False),
        (1220, 'e', True), (1320, 'e', False),
    ]
    assert h_ex.short.history[0]['presses'] == {'q': 1} and h_ex.short.history[1]['reason'] == 'after_clear'

    h_pre = _run_interception(shared=True, preempt=True)
    assert h_pre.physical == [
        (1000, 'k', True), (1070, 'k', False), (1070, 'q', True),
        (1220, 'e', True), (1320, 'e', False), (1320, 'q', False),
    ]
    assert h_pre.short.history[0]['presses'] == {'q': 1} and h_pre.short.history[1]['reason'] == 'after_clear'

    # 3) Already held (no rising edge) and player-occupied MUST NOT trigger after_clear.
    h_held = _run_interception(shared=True, held=True)
    assert h_held.physical == [(1000, 'q', True), (1320, 'q', False)]
    assert [t['reason'] for t in h_held.short.history] == ['intercept']

    h_blk = _run_interception(shared=True, blocked=True)
    assert h_blk.physical == [(1000, 'k', True), (1070, 'k', False)]
    assert [t['reason'] for t in h_blk.short.history] == ['intercept']
    assert h_blk.short.history[0]['yielded'] == {'q': 'player_overlap'}

    # 4) Normal policy keys during intercept gap (NOT co-requested by intercept) MUST NOT trigger after_clear.
    h_gap = _make_run()
    plan_gap = Intercept(
        x=0.5, y=0.5, radius=0.1, lead_ms=250,
        response=dict(steps=[dict(control='q', at_ms=100, duration_ms=80)], preempt_movement=False),
        after_clear=dict(steps=[dict(control='e', duration_ms=80)]),
    )
    h_gap.publish(Drive(view='pan', keys=['q'], keys_ms=300), intercept=plan_gap)
    for ms, x in ((1000, 0.18), (1050, 0.23)):
        sample = NS(frame=ms, ms=ms, policy=1, loss=None, level=1.0,
                    motion=Motion((0.0, 0.0, 1.0), (Movement(1, ms - 950, x, 0.5, 1.0, 0.0, 8, 1.0),)))
        h_gap.short.observe_motion(sample, ms / 1000.0, h_gap.writer.control_epoch, metered=True)
    h_gap.tick(1060)  # 'q' pressed by 'keys' only; intercept step doesn't start until 1160 -> already held!
    h_gap.tick(1250)  # intercept finishes without ever issuing a rising edge
    for ms in (1260, 1300):
        sample = NS(frame=ms, ms=ms, policy=1, loss=None, level=1.0, motion=Motion((0.0, 0.0, 1.0), ()))
        h_gap.short.observe_motion(sample, ms / 1000.0, h_gap.writer.control_epoch, metered=True)
        h_gap.tick(ms + 10)
    assert [t['reason'] for t in h_gap.short.history] == ['intercept']
    assert not any(k == 'e' for _, k, _ in h_gap.physical)


def test_suspended_cancelled_and_cooperative_transfers_attribute_to_true_owner_only(tmp_path):
    # 1) Preempted & suspended reflex (tail chunk only contains 'e') STILL receives transferred_to_player for 'q'.
    for resume, exp_state, exp_presses, exp_phys in (
        (
            500, 'finished', {'q': 1, 'e': 1},
            [(1020, 'q', True), (1080, 'k', True), (1150, 'k', False), (1450, 'e', True), (1520, 'e', False)],
        ),
        (
            0, 'interrupted', {'q': 1},
            [(1020, 'q', True), (1080, 'k', True), (1150, 'k', False)],
        ),
    ):
        h = _make_run(coop=True, trace_dir=tmp_path / f'r{resume}')
        first = ColorCue(region=REGION, hue=0, rise=0.2, control='q', hold_ms=140,
                         follow_up=[dict(control='e', at_ms=350, duration_ms=60)], resume_within_ms=resume)
        second = ColorCue(region=REGION, hue=120, rise=0.2, control='k', hold_ms=60, priority=1)
        h.publish(Drive(view='pan', keys=[], cues=[first, second]))
        h.tick(1000)
        h.tick(1020, cue=0)
        h.player.add('q')
        h.tick(1080, cue=1)
        h.player.clear()
        for t in (1150, 1250, 1350, 1450, 1520):
            h.tick(t)
        assert h.physical == exp_phys
        assert h.transfers == [(1080, 'q')]
        events = list(h.writer.chunks.cue_events)
        assert events[0]['state'] == exp_state and events[0]['presses'] == exp_presses
        assert events[0].get('yielded') == {'q': 'transferred_to_player'}
        assert events[1]['presses'] == {'k': 1} and 'yielded' not in events[1]
        rows = _trace_edges(h.recorder)
        tr_row = next(r for r in rows if r['transferred'])
        assert tr_row['key'] == 'q' and tr_row['origin'] == 'transferred'
        assert tr_row['prediction_frame'] is None and tr_row['trial'] is None

    # 2) Policy-key ControlBusy / transfer never poison active reflex; real reflex player_overlap & hold transfer do.
    h_coop = _make_run(coop=True)
    resp = ActionChunk(steps=[dict(control='q', duration_ms=90), dict(control='e', at_ms=400, duration_ms=100)],
                       preempt_movement=False)
    h_coop.publish(Drive(view='pan', keys=[]), on_loss=resp)
    h_coop.tick(1000)
    h_coop.short.confirm_loss(1050, 1, 1.05, h_coop.writer.control_epoch, sample_ms=1050)
    h_coop.tick(1060)
    h_coop.tick(1160)
    h_coop.publish(Drive(view='pan', keys=['q', 'f'], keys_ms=600))
    h_coop.busy_keys.add('q')
    h_coop.tick(1200)
    assert 'q' not in h_coop.writer.down and 'yielded' not in h_coop.short.history[-1]
    h_coop.busy_keys.clear()
    h_coop.publish(Drive(view='pan', keys=['q', 'f'], keys_ms=600))
    h_coop.tick(1230)
    h_coop.player.add('q')
    h_coop.tick(1260)
    assert 'yielded' not in h_coop.short.history[-1] and h_coop.transfers == [(1260, 'q')]
    h_coop.player.clear()
    h_coop.player.add('e')
    h_coop.tick(1470)
    assert h_coop.short.history[-1]['yielded'] == {'e': 'player_overlap'}
    assert h_coop.short.history[-1]['presses'] == {'q': 1}

    # 3) Reflex-owned hold transferred directly on finish records transferred_to_player.
    h_fin = _make_run(coop=True)
    h_fin.publish(Drive(view='pan', keys=[]),
                  on_loss=ActionChunk(steps=[dict(control='q', duration_ms=120)], preempt_movement=False))
    h_fin.tick(1000)
    h_fin.short.confirm_loss(1050, 1, 1.05, h_fin.writer.control_epoch, sample_ms=1050)
    h_fin.tick(1060)
    h_fin.player.add('q')
    h_fin.tick(1200)
    assert h_fin.transfers == [(1200, 'q')]
    assert h_fin.short.history[-1]['yielded'] == {'q': 'transferred_to_player'}
