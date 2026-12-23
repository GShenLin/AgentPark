"""Offline regressions for realtime input edge ownership, trial attribution, and trace correlation."""
from __future__ import annotations

import json
from types import SimpleNamespace as NS

from src.computer_use.contracts import ControlBusy
from src.computer_use.fast_actor.learning.frame_trace import EpisodeFrameTraceRecorder
from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.realtime.action_space import ActionChunk, ChunkAction
from src.computer_use.realtime.color_cues import ColorCue, CueEdge
from src.computer_use.realtime.cooperation import CooperativePlay
from src.computer_use.realtime.directions import STANDARD
from src.computer_use.realtime.drive import DriveScheduler
from src.computer_use.realtime.drive_contracts import Drive, DriveMatch
from src.computer_use.realtime.move_clock import Forecast, GuardPlan
from src.computer_use.realtime.policy import Box, Signal, Tuning


def _make_harness(controls=('q', 'e', 'f', 'j', 'k', 'mouse_left', 'move_relative'), *,
                  with_short: bool = True, with_partner: bool = False, trace_dir=None):
    physical: list[tuple[int, str, bool]] = []
    clock = [1.0]
    player_held: set[str] = set()
    verify_ok = [lambda key: True]
    busy_keys: set[str] = set()

    def send_edge(key: str, down: bool) -> None:
        if down and key in busy_keys:
            raise ControlBusy(f'{key} busy')
        physical.append((round(clock[0] * 1000), key, down))

    device = NS(
        verify_reflex=lambda key, *args: verify_ok[0](key),
        check=lambda: None,
        reflex_edge=send_edge,
        relinquish_reflex=lambda key: None,
        relative=lambda dx, dy: None,
    )
    inputs = NS(
        dispatched=lambda *args: None,
        relinquish=lambda held: None,
        player=NS(shared_state=lambda: (0, frozenset(player_held))) if with_partner else None,
    )
    scope = NS(max_ms=None, area=Box(x=0, y=0, width=1280, height=720), controls=list(controls))
    episode = Episode((1280, 720), None, (), frozenset(), set(controls)) if with_short else None
    recorder = None
    if episode is not None and trace_dir is not None:
        recorder = EpisodeFrameTraceRecorder(trace_dir, label='ownership', viewport=(1280, 720))
        episode.attach_trace(recorder)
    writer = DriveScheduler(
        device, inputs, 0.0, scope, clock=lambda: clock[0],
        short=episode.short if episode is not None else None,
    )
    if with_partner and writer.partner is None:
        writer.partner = CooperativePlay(inputs, controls)

    def tick(ms: int, generation: int = 1, *, offset=None, stuck: bool = False,
             cue_edges=(), cue_levels=()) -> None:
        clock[0] = ms / 1000.0
        match = DriveMatch(
            score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=generation,
            offset=offset, stuck=stuck, cue_edges=cue_edges, cue_levels=cue_levels,
            response_levels=cue_levels,
        )
        signal = Signal(
            revision=1, seq=ms, captured=clock[0], arrived=clock[0],
            since=1.0, streak=2, match=match, controls=(),
        )
        writer.tick(signal, 1, Tuning(), lambda: False)

    return NS(
        writer=writer, episode=episode, recorder=recorder, physical=physical,
        clock=clock, player=player_held, verify_ok=verify_ok, busy_keys=busy_keys, tick=tick,
    )


def _read_trace_edges(recorder: EpisodeFrameTraceRecorder) -> list[dict]:
    recorder.close(reason='test')
    assert recorder.dir is not None
    return [json.loads(line) for line in (recorder.dir / 'inputs.jsonl').read_text(encoding='utf-8').splitlines()]


def test_cross_policy_keys_not_attributed_to_active_reflex_and_delay_stays_clean(tmp_path):
    h = _make_harness(trace_dir=tmp_path)
    sh = h.episode.short
    response = ActionChunk(
        steps=[dict(control='q', duration_ms=90), dict(control='e', at_ms=400, duration_ms=100)],
        preempt_movement=False,
    )
    sh.publish(1, None, on_loss=response, captured_ms=990)
    h.writer.pending = 1, Drive(view='pan', keys=[])
    h.tick(1000, 1)
    sh.confirm_loss(1050, 1, 1.05, h.writer.control_epoch, sample_ms=1050)
    h.tick(1060, 1)
    h.tick(1160, 1)
    sh.publish(2, None, captured_ms=1170)
    h.writer.pending = 2, Drive(view='pan', keys=['q', 'e', 'f'], keys_ms=580)
    for t in (1200, 1250, 1350, 1450, 1470, 1570, 1800):
        h.tick(t, 2)

    assert h.physical == [
        (1060, 'q', True), (1160, 'q', False),
        (1200, 'q', True), (1200, 'e', True), (1200, 'f', True),
        (1800, 'e', False), (1800, 'f', False), (1800, 'q', False),
    ]
    trial = sh.history[-1]
    assert trial['state'] == 'finished'
    assert trial['presses'] == {'q': 1}
    assert trial['first_press_delay_ms'] == 10

    keys_edges = [e for e in h.episode.edges if e.origin == 'keys']
    assert len(keys_edges) == 6
    assert all(e.prediction_frame is None for e in keys_edges)

    rows = _read_trace_edges(h.recorder)
    assert [r['trial'] for r in rows[:2]] == [
        {'reason': 'confirmed_loss', 'frame': 1050, 'rule': None, 'move': None, 'impact_key': None},
        {'reason': 'confirmed_loss', 'frame': 1050, 'rule': None, 'move': None, 'impact_key': None},
    ]
    assert all(r['prediction_frame'] is None and r['trial'] is None for r in rows[2:])

    # Delayed first reflex step: earlier policy keys on the same control must NOT stamp first_press_delay_ms.
    h2 = _make_harness()
    sh2 = h2.episode.short
    delayed = ActionChunk(steps=[dict(control='q', at_ms=200, duration_ms=90)], preempt_movement=False)
    sh2.publish(1, None, on_loss=delayed, captured_ms=990)
    h2.writer.pending = 1, Drive(view='pan', keys=[])
    h2.tick(1000, 1)
    sh2.confirm_loss(1000, 1, 1.00, h2.writer.control_epoch, sample_ms=1000)
    h2.tick(1010, 1)
    sh2.publish(2, None, captured_ms=1020)
    h2.writer.pending = 2, Drive(view='pan', keys=['q'], keys_ms=80)
    h2.tick(1050, 2)
    assert 'first_press_delay_ms' not in sh2.history[-1]
    assert sh2.history[-1]['presses'] == {}
    h2.tick(1140, 2)
    h2.tick(1220, 2)
    h2.tick(1320, 2)
    assert sh2.history[-1]['presses'] == {'q': 1}
    assert sh2.history[-1]['first_press_delay_ms'] == 220


def test_same_reflex_continues_across_policy_renewal_with_full_attribution(tmp_path):
    h = _make_harness(trace_dir=tmp_path)
    sh = h.episode.short
    response = ActionChunk(
        steps=[dict(control='q', duration_ms=90), dict(control='e', at_ms=400, duration_ms=100)],
        preempt_movement=False,
    )
    sh.publish(1, None, on_loss=response, captured_ms=990)
    h.writer.pending = 1, Drive(view='pan', keys=[])
    h.tick(1000, 1)
    sh.confirm_loss(1050, 1, 1.05, h.writer.control_epoch, sample_ms=1050)
    h.tick(1060, 1)
    h.tick(1160, 1)
    sh.publish(2, None, captured_ms=1170)
    h.writer.pending = 2, Drive(view='pan', keys=['f'], keys_ms=580)
    for t in (1200, 1470, 1570, 1800):
        h.tick(t, 2)

    assert h.physical == [
        (1060, 'q', True), (1160, 'q', False),
        (1200, 'f', True),
        (1470, 'e', True), (1570, 'e', False),
        (1800, 'f', False),
    ]
    assert sh.history[-1]['presses'] == {'q': 1, 'e': 1}
    e_edges = [e for e in h.episode.edges if e.key == 'e']
    assert len(e_edges) == 2
    assert all(e.policy == 2 and e.origin == 'reflex:confirmed_loss' and e.prediction_frame == 1050 for e in e_edges)
    f_edges = [e for e in h.episode.edges if e.key == 'f']
    assert all(e.origin == 'keys' and e.prediction_frame is None for e in f_edges)

    rows = _read_trace_edges(h.recorder)
    e_rows = [r for r in rows if r['key'] == 'e']
    assert all(r['trial']['frame'] == 1050 and r['origin'] == 'reflex:confirmed_loss' for r in e_rows)
    assert all(r['trial'] is None for r in rows if r['key'] == 'f')


def test_shared_key_preserves_shared_origin_and_uncertainty_without_reflex_credit(tmp_path):
    h = _make_harness(trace_dir=tmp_path)
    sh = h.episode.short
    response = ActionChunk(
        steps=[dict(control='q', duration_ms=90), dict(control='e', duration_ms=90)],
        preempt_movement=False,
    )
    sh.publish(1, None, on_loss=response, captured_ms=990)
    h.writer.pending = 1, Drive(view='pan', keys=['q'], keys_ms=400)
    sh.confirm_loss(1050, 1, 1.05, h.writer.control_epoch, sample_ms=1050)
    h.tick(1060, 1)
    h.tick(1160, 1)
    h.tick(1470, 1)

    assert h.physical == [(1060, 'q', True), (1060, 'e', True), (1160, 'e', False), (1470, 'q', False)]
    trial = sh.history[-1]
    assert trial['state'] == 'finished'
    assert trial['presses'] == {'e': 1}
    assert trial['first_press_delay_ms'] == 10

    q_edges = [e for e in h.episode.edges if e.key == 'q']
    e_edges = [e for e in h.episode.edges if e.key == 'e']
    assert all(e.origin == 'shared' and e.prediction_frame is None for e in q_edges)
    assert all(e.origin == 'reflex:confirmed_loss' and e.prediction_frame == 1050 for e in e_edges)

    rows = _read_trace_edges(h.recorder)
    assert all(r['origin'] == 'shared' and r['prediction_frame'] is None and r['trial'] is None
               for r in rows if r['key'] == 'q')
    assert all(r['origin'] == 'reflex:confirmed_loss' and r['prediction_frame'] == 1050
               and r['trial']['frame'] == 1050 for r in rows if r['key'] == 'e')


def test_mouse_button_shared_cooldown_preempt_and_automatic_boundaries(tmp_path):
    # 1) Active button + non-preempting reflex on same mouse key -> 'shared', pulses & order unchanged.
    h_same = _make_harness(trace_dir=tmp_path / 'same')
    sh = h_same.episode.short
    loss = ActionChunk(steps=[dict(control='mouse_left', at_ms=0, duration_ms=90)], preempt_movement=False)
    sh.publish(1, None, on_loss=loss, captured_ms=990)
    h_same.writer.pending = 1, Drive(view='pan', keys=[], button='mouse_left', hold_ms=70, interval_ms=300)
    sh.confirm_loss(1050, 1, 1.05, h_same.writer.control_epoch, sample_ms=1050)
    for ms in (1060, 1140, 1160, 1260, 1270, 1360, 1440, 1460):
        h_same.tick(ms, 1)
    assert h_same.physical == [
        (1060, 'mouse_left', True), (1160, 'mouse_left', False),
        (1360, 'mouse_left', True), (1440, 'mouse_left', False),
    ]
    assert h_same.writer.pulses == 2
    assert sh.history[-1]['presses'] == {} and 'first_press_delay_ms' not in sh.history[-1]
    assert [(e.ms, e.down, e.origin, e.prediction_frame) for e in h_same.episode.edges] == [
        (1060, True, 'shared', None), (1160, False, 'shared', None),
        (1360, True, 'button', None), (1440, False, 'button', None),
    ]
    same_rows = _read_trace_edges(h_same.recorder)
    assert all(r['trial'] is None and r['prediction_frame'] is None for r in same_rows)

    # 2) Button in cooldown (offset=200) or suppressed by preempt_movement=True keeps exclusive reflex attribution.
    #    Activation at 1060 + 200 = 1260ms fires on-time at 1260 (delay 210ms from sample 1050), never early at 1259,
    #    and only shifts to 1270 (delay 220ms) when no tick occurs at 1260.
    for offset, preempt, middle, exp_down_ms, exp_pulses in (
        (200, False, (1260,), 1260, 2),
        (200, False, (), 1270, 2),
        (200, False, (1259,), 1270, 2),
        (200, False, (1259, 1260), 1260, 2),
        (0, True, (1260,), 1060, 1),
    ):
        h = _make_harness()
        sh_i = h.episode.short
        chunk = ActionChunk(steps=[dict(control='mouse_left', at_ms=offset, duration_ms=90)], preempt_movement=preempt)
        sh_i.publish(1, None, on_loss=chunk, captured_ms=990)
        h.writer.pending = 1, Drive(view='pan', keys=[], button='mouse_left', hold_ms=70, interval_ms=300)
        sh_i.confirm_loss(1050, 1, 1.05, h.writer.control_epoch, sample_ms=1050)
        for ms in (1060, 1140, 1160, *middle, 1270, 1360, 1440, 1460):
            h.tick(ms, 1)
        assert h.writer.pulses == exp_pulses
        assert sh_i.history[-1]['presses'] == {'mouse_left': 1}
        assert sh_i.history[-1]['first_press_delay_ms'] == exp_down_ms - 1050
        reflex_edges = [e for e in h.episode.edges if e.origin == 'reflex:confirmed_loss']
        assert len(reflex_edges) == 2 and all(e.prediction_frame == 1050 for e in reflex_edges)
        assert [e.ms for e in reflex_edges if e.down] == [exp_down_ms]
        assert [ms for ms, key, down in h.physical if key == 'mouse_left' and down and ms == exp_down_ms] == [exp_down_ms]
        h.writer.release()

    # 3) Policy button pulse during reflex gap is NOT attributed to reflex.
    h_btn = _make_harness()
    sh_b = h_btn.episode.short
    response = ActionChunk(
        steps=[dict(control='q', duration_ms=90), dict(control='mouse_left', at_ms=400, duration_ms=100)],
        preempt_movement=False,
    )
    sh_b.publish(1, None, on_loss=response, captured_ms=990)
    h_btn.writer.pending = 1, Drive(view='pan', keys=[], button='mouse_left', hold_ms=70, interval_ms=300)
    h_btn.tick(1000, 1)
    h_btn.tick(1080, 1)
    sh_b.confirm_loss(1100, 1, 1.10, h_btn.writer.control_epoch, sample_ms=1100)
    h_btn.tick(1110, 1)
    h_btn.tick(1210, 1)
    h_btn.tick(1320, 1)
    h_btn.tick(1400, 1)
    btn_edges = [e for e in h_btn.episode.edges if e.key == 'mouse_left' and e.ms == 1320]
    assert len(btn_edges) == 1 and btn_edges[0].origin == 'button' and btn_edges[0].prediction_frame is None
    assert sh_b.history[-1]['presses'] == {'q': 1}

    # 4) Automatic sidestep does NOT credit admitted base chunk presses.
    h_auto = _make_harness(controls=('w', 'a', 's', 'd', 'q', 'mouse_left'), with_short=False)
    cue = ColorCue(region=Box(x=0, y=0, width=24, height=24), hue=0, rise=0.2, control='q', hold_ms=100)
    h_auto.writer.pending = 1, Drive(view='pan', keys=[], cues=[cue])
    h_auto.tick(1000, 1)
    h_auto.tick(1020, 1, cue_edges=(CueEdge(0),))
    base_chunk = ActionChunk(
        steps=[dict(control='mouse_left', duration_ms=80), dict(control='d', at_ms=250, duration_ms=80)],
        preempt_movement=False,
    )
    h_auto.writer.pending = 2, Drive(view='pan', keys=['w'], cues=[cue], chunk=base_chunk, chunk_wait_ms=500)
    h_auto.tick(1050, 2)
    h_auto.tick(1130, 2, stuck=True, offset=0.2)
    assert h_auto.writer.down == {'w', 'd', 'mouse_left'}
    assert h_auto.writer.chunks.admissions[-1]['presses'] == {'mouse_left': 1}


def test_preemption_retrigger_and_camera_move_preserve_exact_hold_ownership(tmp_path):
    h = _make_harness(trace_dir=tmp_path)
    sh = h.episode.short
    guard = GuardPlan(control='j', hold_ms=180, earliest_ms=260, latest_ms=60, interrupt=True)
    move = NS(number=7, experiment=lambda plan, **kw: 120)
    sh.publish(1, None, guard=guard, captured_ms=990)
    h.writer.pending = 1, Drive(view='pan', keys=['q'], yaw=600, pan_ms=800)
    h.tick(1000, 1)
    assert h.writer.down == {'q'}

    # First timed_guard preempts policy 'q' -> 'q' release must NOT inherit timed_guard trial!
    f1 = Forecast(move=7, frame=1010, ms=1010, contact_ms=1260, score=0.9, tempo=1.0, validated=True)
    sh.offer_contact(f1, move, 1, 1.01, h.writer.control_epoch)
    t1 = round(sh.appointment.due * 1000) + 10
    h.tick(t1, 1)
    assert 'j' in h.writer.down and 'q' not in h.writer.down

    # Second timed_guard preempts first and retriggers 'j' -> release of 'j' belongs to f1, press & final release to f2!
    f2 = Forecast(move=7, frame=t1 + 20, ms=t1 + 20, contact_ms=t1 + 260, score=0.9, tempo=1.0, validated=True)
    sh.offer_contact(f2, move, 1, (t1 + 20) / 1000.0, h.writer.control_epoch)
    t2 = round(sh.appointment.due * 1000) + 10
    h.tick(t2, 1)       # retrigger releases f1's 'j'
    h.tick(t2 + 10, 1)  # presses f2's 'j'
    h.tick(t2 + 220, 1) # finishes f2 and releases f2's 'j'

    rows = _read_trace_edges(h.recorder)
    q_release = next(r for r in rows if r['key'] == 'q' and not r['down'])
    assert q_release['origin'] == 'keys' and q_release['prediction_frame'] is None and q_release['trial'] is None

    j_rows = [r for r in rows if r['key'] == 'j']
    assert [(r['down'], r['prediction_frame'], r['trial']['frame']) for r in j_rows] == [
        (True, f1.frame, f1.frame),
        (False, f1.frame, f1.frame),
        (True, f2.frame, f2.frame),
        (False, f2.frame, f2.frame),
    ]

    cam_rows = [r for r in rows if r['key'] == 'move_relative']
    assert cam_rows and all(r['prediction_frame'] is None and r['trial'] is None for r in cam_rows)


def test_reaction_evidence_separates_reflex_action_order_from_keys_shared_and_base():
    h = _make_harness(controls=('q', 'e', 'f', 'k'), with_short=False)
    cue = ColorCue(region=Box(x=0, y=0, width=24, height=24), hue=0, pattern='left_bar',
                   below=0.3, control='q', hold_ms=100, confirmations=2)
    h.writer.pending = 1, Drive(view='pan', keys=[], cues=[cue])
    h.tick(1000, 1, cue_levels=((0, 0.2),))
    # Trigger a non-preempting reaction event tracked by ReactionEvidence to test concurrent keys/shared/reflex.
    event = dict(frame=1010, policy=1, control='q', state='active', presses={})
    chunk = ActionChunk(
        steps=[dict(control='q', duration_ms=80), dict(control='e', at_ms=200, duration_ms=80)],
        preempt_movement=False,
    )
    assert h.writer.chunks.trigger_reflex(chunk, 'custom_react', 1.01, cooldown_ms=0, event=event)
    signal = NS(revision=1, seq=1010, captured=1.01, match=NS(cue_levels=((0, 0.2),)))
    h.writer.chunks.evidence.begin(event, [cue], signal, reflex_triggers=h.writer.chunks.reflex_triggers)

    h.tick(1020, 1, cue_levels=((0, 0.2),))  # exclusive reflex 'q' -> action_order
    assert [a['control'] for a in event['action_order']] == ['q']
    assert h.writer.chunks.evidence.intervening == []
    h.tick(1100, 1, cue_levels=((0, 0.2),))  # release reflex 'q' before gap

    # Renew with policy keys ['q'] during gap: 'q' is 'keys' (in chunk controls_used!), NOT action_order.
    h.writer.pending = 2, Drive(view='pan', keys=['q'], keys_ms=120, cues=[cue])
    h.tick(1120, 2, cue_levels=((0, 0.2),))
    assert [a['control'] for a in event['action_order']] == ['q']
    assert event['presses'] == {'q': 1}
    assert h.writer.chunks.evidence.intervening[-1]['control'] == 'q'
    assert h.writer.chunks.evidence.intervening[-1]['source'] == 'keys'

    # At 1220: policy 'e' + reflex step 'e' -> 'shared' -> goes to intervening(source='shared'), NOT action_order!
    h.writer.pending = 3, Drive(view='pan', keys=['e'], keys_ms=120, cues=[cue])
    h.tick(1220, 3, cue_levels=((0, 0.2),))
    assert [a['control'] for a in event['action_order']] == ['q']
    assert event['presses'] == {'q': 1}
    assert h.writer.chunks.evidence.intervening[-1]['control'] == 'e'
    assert h.writer.chunks.evidence.intervening[-1]['source'] == 'shared'

    # Finish reaction, then run base chunk ('k') + policy keys ('f'): intervening distinguishes 'base' vs 'keys'.
    base = ActionChunk(steps=[dict(control='k', duration_ms=80)], preempt_movement=False)
    h.writer.pending = 4, Drive(view='pan', keys=['f'], keys_ms=200, cues=[cue], chunk=base)
    h.tick(1360, 4, cue_levels=((0, 0.2),))
    assert event['state'] == 'finished'
    post = {(p['control'], p['source']) for p in h.writer.chunks.evidence.intervening}
    assert ('k', 'base') in post and ('f', 'keys') in post
