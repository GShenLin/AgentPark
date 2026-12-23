"""Offline regressions for shared-hold transfer, active-hold transfer vs overlap, and same-key reflex relay."""
from __future__ import annotations

import json
from types import SimpleNamespace as NS

import pytest

from src.computer_use.fast_actor.learning.frame_trace import EpisodeFrameTraceRecorder
from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.realtime.action_space import ActionChunk
from src.computer_use.realtime.color_cues import ColorCue, CueEdge
from src.computer_use.realtime.cooperation import CooperativePlay
from src.computer_use.realtime.directions import STANDARD
from src.computer_use.realtime.drive import DriveScheduler
from src.computer_use.realtime.drive_contracts import Drive, DriveMatch
from src.computer_use.realtime.interception import Intercept
from src.computer_use.realtime.policy import Box, Signal, Tuning
from src.computer_use.realtime.trajectory import Motion, Movement

REGION = Box(x=0, y=0, width=24, height=24)


def _make_coop_run(*, controls=('w', 'a', 's', 'd', 'q', 'e', 'f', 'k', 'mouse_left'), trace_dir=None):
    physical: list[tuple[int, str, bool]] = []
    transfers: list[tuple[int, str]] = []
    player_held: set[str] = set()
    clock = [0.0]

    device = NS(
        verify_reflex=lambda *args: True,
        check=lambda: None,
        reflex_edge=lambda key, down: physical.append((round(clock[0] * 1000), key, down)),
        relinquish_reflex=lambda key: transfers.append((round(clock[0] * 1000), key)),
    )
    inputs = NS(
        dispatched=lambda *args: None,
        relinquish=lambda *args: None,
        player=NS(shared_state=lambda: (0, frozenset(player_held))),
    )
    scope = NS(max_ms=None, area=Box(x=0, y=0, width=1280, height=720), controls=list(controls))
    episode = Episode((1280, 720), None, (), frozenset(), set(controls))
    recorder = None
    if trace_dir is not None:
        recorder = EpisodeFrameTraceRecorder(trace_dir, label='transfer', viewport=(1280, 720))
        episode.attach_trace(recorder)
    writer = DriveScheduler(device, inputs, 0.0, scope, clock=lambda: clock[0], short=episode.short)
    if writer.partner is None:
        writer.partner = CooperativePlay(inputs, controls)

    gen = [0]

    def publish(drive: Drive, *, on_loss=None, intercept=None) -> int:
        drive.authorize(scope)
        gen[0] += 1
        episode.short.publish(gen[0], None, on_loss=on_loss, intercept=intercept, captured_ms=round(clock[0] * 1000))
        writer.pending = gen[0], drive
        return gen[0]

    def tick(ms: int, *, cue: int | None = None) -> None:
        clock[0] = ms / 1000.0
        match = DriveMatch(
            score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=gen[0],
            offset=None, cue_edges=() if cue is None else (CueEdge(cue),),
        )
        signal = Signal(revision=1, seq=ms, captured=clock[0], arrived=clock[0],
                        since=1.0, streak=2, match=match, controls=())
        writer.tick(signal, 1, Tuning(), lambda: False)
        assert writer.stop_reason is None

    return NS(
        writer=writer, episode=episode, short=episode.short, recorder=recorder,
        physical=physical, transfers=transfers, player=player_held, publish=publish, tick=tick,
    )


def _trace_rows(recorder: EpisodeFrameTraceRecorder) -> list[dict]:
    recorder.close(reason='test')
    assert recorder.dir is not None
    return [json.loads(line) for line in (recorder.dir / 'inputs.jsonl').read_text(encoding='utf-8').splitlines()]


def _replay_takeover(sources: str, takeover: int | None, *, tail: bool = True,
                     control: str = 'q', trace_dir=None):
    h = _make_coop_run(trace_dir=trace_dir)
    pause = ColorCue(region=REGION, hue=40, rise=0.2, control='k', hold_ms=60)
    keys = [control] if sources in ('shared', 'policy') else []
    steps = [dict(control=control, duration_ms=80)] if sources != 'policy' else []
    if tail:
        steps.append(dict(control='f', duration_ms=160))
    plan = Intercept(
        x=0.5, y=0.5, radius=0.1, lead_ms=250,
        response=dict(steps=steps, preempt_movement=False),
        after_clear=dict(steps=[dict(control='e', duration_ms=80)]),
    )
    h.publish(
        Drive(view='pan', keys=keys, cues=[pause], button=control if sources == 'button' else None,
              hold_ms=70, interval_ms=500),
        intercept=plan,
    )
    h.tick(1000, cue=0)

    def observe(ms: int, x: float | None = None) -> None:
        tracks = () if x is None else (Movement(1, ms - 950, x, 0.5, 1.0, 0.0, 8, 1.0),)
        sample = NS(frame=ms, ms=ms, policy=1, loss=None, level=1.0, motion=Motion((0.0, 0.0, 1.0), tracks))
        h.short.observe_motion(sample, ms / 1000.0, h.writer.control_epoch, metered=True)

    observe(1000, 0.18)
    observe(1050, 0.23)
    for t in (1070, 1110, 1160, 1210, 1240):
        if t == takeover:
            h.player.add(control)
        h.tick(t)
        if t == 1160:
            observe(1165)
    observe(1250)
    h.tick(1260)
    observe(1290)
    h.tick(1300)
    h.tick(1390)
    h.writer.release()
    return h


@pytest.mark.parametrize(
    ('sources', 'takeover', 'tail', 'control'),
    [
        ('shared', 1110, True, 'q'),
        ('shared', 1160, True, 'q'),
        ('shared', 1160, False, 'q'),
        ('shared', 1160, True, 'mouse_left'),
        ('button', 1110, True, 'mouse_left'),
        ('button', 1160, True, 'mouse_left'),
        ('exclusive', 1110, True, 'q'),
        ('exclusive', 1160, True, 'q'),
        ('exclusive', 1160, False, 'q'),
    ],
)
def test_participating_hold_transfer_records_transfer_and_blocks_after_clear(
    tmp_path, sources: str, takeover: int, tail: bool, control: str,
):
    h = _replay_takeover(sources, takeover, tail=tail, control=control, trace_dir=tmp_path)
    ev = h.short.history[0]
    assert h.transfers == [(takeover, control)]
    assert not any(k == control and not d for _, k, d in h.physical)
    assert not any(k == 'e' for _, k, _ in h.physical)
    assert ev.get('yielded') == {control: 'transferred_to_player'}
    if sources in ('shared', 'button'):
        assert control not in ev['presses']
        assert ev.get('shared_presses') == {control: 1}
        assert all(e.prediction_frame is None for e in h.episode.edges if e.key == control)
        if not tail:
            assert 'first_press_delay_ms' not in ev
    rows = _trace_rows(h.recorder)
    tr = next(r for r in rows if r['transferred'])
    assert tr['key'] == control and tr['origin'] == 'transferred'
    assert tr['prediction_frame'] is None and tr['trial'] is None


@pytest.mark.parametrize(
    ('sources', 'takeover', 'control', 'expect_followup', 'expect_yield'),
    [
        ('shared', None, 'q', True, None),
        ('button', None, 'mouse_left', True, None),
        ('exclusive', None, 'q', True, None),
        ('shared', 1070, 'q', False, {'q': 'player_overlap'}),
        ('button', 1070, 'mouse_left', False, {'mouse_left': 'player_overlap'}),
        ('exclusive', 1070, 'q', False, {'q': 'player_overlap'}),
        ('policy', None, 'q', True, None),
        ('policy', 1070, 'q', True, None),
        ('policy', 1110, 'q', True, None),
        ('policy', 1160, 'q', True, None),
    ],
)
def test_takeover_controls_preserve_uncontested_shared_prepress_overlap_and_policy_isolation(
    sources: str, takeover: int | None, control: str, expect_followup: bool, expect_yield: dict | None,
):
    h = _replay_takeover(sources, takeover, control=control)
    ev = h.short.history[0]
    assert ev.get('yielded') == expect_yield
    assert any(k == 'e' and d for _, k, d in h.physical) is expect_followup
    if sources in ('shared', 'button'):
        assert control not in ev['presses']
        assert all(e.prediction_frame is None for e in h.episode.edges if e.key == control)
        if takeover is None:
            ctrl_edges = [e for e in h.episode.edges if e.key == control]
            assert [(e.down, e.origin) for e in ctrl_edges] == [(True, 'shared'), (False, 'shared')]


@pytest.mark.parametrize('shared_initial', [False, True])
def test_same_key_reflex_relay_transfers_original_participant_and_overlaps_new_reflex(
    tmp_path, shared_initial: bool,
):
    h = _make_coop_run(trace_dir=tmp_path)
    if shared_initial:
        # Initial hold is co-initiated by policy keys=['q'] + non-preempting confirmed_loss('q').
        cue_new = ColorCue(region=REGION, hue=120, rise=0.2, control='q', hold_ms=90, priority=1)
        h.publish(
            Drive(view='pan', keys=['q'], keys_ms=400, cues=[cue_new]),
            on_loss=ActionChunk(steps=[dict(control='q', duration_ms=140)], preempt_movement=False),
        )
        h.short.confirm_loss(1010, 1, 1.01, h.writer.control_epoch, sample_ms=1010)
        h.tick(1020)
        old_ev = h.short.history[0]
        assert old_ev['presses'] == {} and old_ev.get('shared_presses') == {'q': 1}
        h.player.add('q')
        h.tick(1080, cue=0)
        new_ev = h.writer.chunks.cue_events[0]
    else:
        # Initial hold is exclusively owned by Cue 0 ('q'); Cue 1 ('q', higher priority) preempts it on same key.
        first = ColorCue(region=REGION, hue=0, rise=0.2, control='q', hold_ms=140,
                         follow_up=[dict(control='e', at_ms=350, duration_ms=60)], resume_within_ms=500)
        second = ColorCue(region=REGION, hue=120, rise=0.2, control='q', hold_ms=90, priority=1)
        h.publish(Drive(view='pan', keys=[], cues=[first, second]))
        h.tick(1000)
        h.tick(1020, cue=0)
        old_ev = h.writer.chunks.cue_events[0]
        h.player.add('q')
        h.tick(1080, cue=1)
        new_ev = h.writer.chunks.cue_events[1]

    assert h.transfers == [(1080, 'q')]
    assert h.physical == [(1020, 'q', True)]
    assert old_ev.get('yielded') == {'q': 'transferred_to_player'}
    assert new_ev.get('yielded') == {'q': 'player_overlap'}
    assert new_ev['presses'] == {}
    rows = _trace_rows(h.recorder)
    tr = next(r for r in rows if r['transferred'])
    assert tr['key'] == 'q' and tr['origin'] == 'transferred'
    assert tr['prediction_frame'] is None and tr['trial'] is None


def test_policy_hold_relay_and_opposing_axis_keep_overlap_distinct_from_transfer():
    # 1) Pure policy 'q' held, then new reflex requests 'q' while player owns 'q': transfer happens, new reflex gets overlap.
    h1 = _make_coop_run()
    cue = ColorCue(region=REGION, hue=0, rise=0.2, control='q', hold_ms=90)
    h1.publish(Drive(view='pan', keys=['q'], keys_ms=400, cues=[cue]))
    h1.tick(1000)
    assert h1.physical == [(1000, 'q', True)]
    h1.player.add('q')
    h1.tick(1060, cue=0)
    assert h1.transfers == [(1060, 'q')]
    assert h1.physical == [(1000, 'q', True)]
    assert h1.writer.chunks.cue_events[0]['yielded'] == {'q': 'player_overlap'}

    # 2) Active reflex holds 'w', player presses opposing 's' (not 'w'): normal physical release, reflex gets player_overlap.
    h2 = _make_coop_run()
    h2.short.directions = STANDARD
    cue_w = ColorCue(region=REGION, hue=0, rise=0.2, control='w', hold_ms=140)
    h2.publish(Drive(view='pan', keys=[], cues=[cue_w]))
    h2.tick(1000)
    h2.tick(1020, cue=0)
    h2.player.add('s')
    h2.tick(1060)
    assert h2.transfers == []
    assert h2.physical == [(1020, 'w', True), (1060, 'w', False)]
    assert h2.writer.chunks.cue_events[0]['yielded'] == {'w': 'player_overlap'}
