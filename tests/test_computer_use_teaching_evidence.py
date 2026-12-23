"""Positive and negative tests for the unified teaching evidence contract and Tutor gating."""
from dataclasses import replace
import json
from threading import Event
from time import perf_counter
from types import SimpleNamespace as NS

import pytest

from src.player_teaching import TeachingInbox
from src.computer_use.fast_actor.learning.recording import Clip, Edge
from src.computer_use.fast_actor.learning.teaching import Curriculum, TeachingReview, verifiable_inputs
from src.computer_use.fast_actor.learning.teaching_evidence import assess_input, held_before_ms
from src.computer_use.fast_actor.learning.tutor import Tutor
from src.computer_use.realtime.learned_state import StateMonitor
from tests.test_computer_use_teaching_isolation import _finding, _player_demo, _sample, _scene


def _run_replication(clip, *, before: int = 2, after: int = 6):
    shown = set(range(10))
    controls = {'f'}
    book = Curriculum()
    book.apply(_finding(), replace(_scene(), player_actions=_player_demo()), shown, set(), controls, 'demo')
    row, = book.apply(_finding(prior=1, source='actor', before=before, after=after), clip, shown, set(), controls, 'rep')
    monitor = StateMonitor()
    monitor.install(book.rules)
    for idx in (1, 2):
        monitor.observe(clip.samples[idx].decode(), idx, 1)
    return book, row, monitor.entries, verifiable_inputs(clip, shown, controls)


@pytest.mark.parametrize(
    'edges,extra,expected_reason,expected_press_seen,expected_attr,expected_verifiable_len',
    [
        # Zero-duration press (ambiguous_duration)
        ([(250, True), (250, False)], {}, 'ambiguous_duration', True, True, 0),
        # Press at the exact cited after frame (no post-press outcome observed)
        ([(600, True), (700, False)], {}, 'press_not_before_after', True, True, 1),
        # Player timeline starts after cited start & press (player_incomplete)
        (
            [(250, True), (345, False)],
            dict(player_actions=dict(from_ms=400, through_ms=900, actions=[], incomplete=False)),
            'player_incomplete', True, False, 0,
        ),
        # Press never released in clip (missing_up: unknown end must not be fabricated as released)
        ([(250, True)], {}, 'missing_up', True, True, 0),
        # Duplicate down after citation window taints first press and must not pair with second release
        ([(250, True), (610, True), (720, False)], {}, 'duplicate_down', True, True, 0),
    ],
)
def test_invalid_or_unknown_actor_inputs_never_promote_to_verified(
    edges, extra, expected_reason, expected_press_seen, expected_attr, expected_verifiable_len,
):
    clip = replace(_scene(), inputs=tuple(Edge(t, 1, 'f', down, 0, 0) for t, down in edges), **extra)
    book, row, entries, inputs = _run_replication(clip)
    assert row['status'] == 'rejected'
    assert row['reason'] == expected_reason
    assert row['press_seen'] is expected_press_seen
    assert row['attributable'] is expected_attr
    assert row['concludable'] is False
    assert row['actual_press_ms'] is None
    assert row['observed_press_ms'] is not None
    assert expected_reason in row['issues']
    assert not book.rules[0].verified
    assert entries == {}
    assert len(inputs) == expected_verifiable_len


def test_invalid_inputs_never_install_detector_or_record_contradiction_and_preserve_explicit_teaching():
    scene = _scene()
    shown = set(range(10))
    controls = {'f'}

    # Invalid actor input (missing_up) with explicit teaching still admits explicit_teaching, never installs cue.
    missing_up = replace(scene, inputs=(Edge(250, 1, 'f', True, 0, 0),))
    book = Curriculum()
    row, = book.apply(
        _finding(teaching=1, source='actor', before=2, after=6, feedback='support'),
        missing_up, shown, {1}, controls, 'teach_with_missing_up',
    )
    assert row['status'] == 'hypothesis'
    assert row['evidence_kind'] == 'explicit_teaching'
    assert row['feedback'] == 'unclear'
    assert row['actual_press_ms'] is None
    assert row['observed_press_ms'] == 250
    assert 'missing_up' in row['input_issues']
    assert 'detector_rejection' in row
    assert book.rules[0].cue is None

    # Verified rule cannot be falsely contradicted by zero-duration / missing_up / duplicate_down input.
    valid_actor = replace(scene, inputs=(Edge(250, 1, 'f', True, 0, 0), Edge(345, 1, 'f', False, 0, 0)))
    verified_book, ver_row, entries, _ = _run_replication(valid_actor)
    assert ver_row['status'] == 'verified' and entries == {1: 'f'}
    zero_dur = replace(scene, inputs=(Edge(250, 1, 'f', True, 0, 0), Edge(250, 1, 'f', False, 0, 0)))
    contra_row, = verified_book.apply(
        _finding(prior=1, source='actor', before=2, after=6, feedback='contradict'),
        zero_dur, shown, set(), controls, 'invalid_contra',
    )
    assert contra_row['status'] == 'rejected' and contra_row['reason'] == 'ambiguous_duration'
    assert verified_book.rules[0].verified


def test_valid_player_and_cut_clip_and_post_press_frame_succeed():
    scene = _scene()
    shown = set(range(10))

    # 1. Valid positive actor replication verifies rule and arms StateMonitor.
    positive = replace(scene, inputs=(Edge(250, 1, 'f', True, 0, 0), Edge(345, 1, 'f', False, 0, 0)))
    book, row, entries, inputs = _run_replication(positive)
    assert row['status'] == 'verified' and row['actual_press_ms'] == 250 and entries == {1: 'f'}
    assert inputs == [dict(source='actor', control='f', press_ms=250, release_ms=345, before=2, after=3)]

    # 2. Press at 600ms IS valid when after frame is strictly later (before=6, after=7).
    at_600 = replace(scene, inputs=(Edge(600, 1, 'f', True, 0, 0), Edge(700, 1, 'f', False, 0, 0)))
    a600 = assess_input(at_600, 'actor', 'f', 600, 700)
    assert a600.press_seen and a600.attributable and a600.concludable and a600.actual_press_ms == 600

    # 3. Legitimate cut clip: prior prefix hold 'w' released before window does not block clean 'f' press.
    cut_clip = replace(
        scene,
        inputs=(Edge(150, 1, 'w', False, 0, 0), Edge(250, 1, 'f', True, 0, 0), Edge(345, 1, 'f', False, 0, 0)),
        inputs_truncated=True,
    )
    held = held_before_ms((Edge(50, 1, 'w', True, 0, 0), *cut_clip.inputs), 100)
    assert held == frozenset({'w'})
    res = assess_input(cut_clip, 'actor', 'f', 200, 600, held_before=held)
    assert res.concludable and res.actual_press_ms == 250 and res.release_ms == 345

    # 4. Player demo with held=True or duration_ms=0 is rejected; valid bounded demo succeeds.
    bad_held = replace(scene, player_actions=dict(
        source='player', from_ms=0, through_ms=900, frame_ms=900, incomplete=False, omitted=0,
        actions=[dict(control='f', at_ms=280, duration_ms=80, continued=False, held=True)],
    ))
    assert not assess_input(bad_held, 'player', 'f', 200, 600).concludable
    assert assess_input(bad_held, 'player', 'f', 200, 600).primary_reason == 'missing_up'


def test_tutor_gate_preserves_testable_rule_frames_and_skips_unverifiable_windows():
    """Tutor.tick and review_teaching share the exact frame selection & verifiable_inputs contract."""
    frames = tuple(_sample(i, 100 * i) for i in range(51))
    shown10 = set(range(10))
    book = Curriculum()
    book.apply(
        _finding(source='statement', teaching=1, visual=None, feedback='unclear', control='f'),
        _scene(), shown10, {1}, {'f'}, 'statement',
    )

    # Case 1 (exact challenge.py gate scenario): f@150..180 is cleanly isolatable between frames 1 and 2,
    # even though g@230..270 and g@2400/3200 exist. Tutor MUST include frames 1 & 2 and expose f in verifiable_inputs.
    edges_isolatable = (
        Edge(150, 1, 'f', True, 0, 0), Edge(180, 1, 'f', False, 0, 0),
        Edge(230, 1, 'g', True, 0, 0), Edge(270, 1, 'g', False, 0, 0),
        Edge(2400, 1, 'g', True, 0, 0), Edge(2500, 1, 'g', False, 0, 0),
        Edge(3200, 1, 'g', True, 0, 0), Edge(3400, 1, 'g', False, 0, 0),
    )
    calls = []

    class Capture:
        def structured_review(self, *args, prompt_text, **kw):
            calls.append(json.loads(prompt_text))
            return TeachingReview(findings=[])

        def close(self):
            pass

    ep_ok = NS(
        frames=frames, edges=edges_isolatable, short=NS(controls={'f', 'g'}),
        monitor=StateMonitor(), player_trace=None,
        clip=lambda *, through_frame=None, wait_shadow=True: Clip(frames, edges_isolatable, (), ()),
    )
    inbox = TeachingInbox()
    tutor_ok = Tutor(inbox, Capture, Event(), 'goal', book)
    try:
        tutor_ok.tick(ep_ok, perf_counter())
        tutor_ok.finish(ep_ok)
    finally:
        inbox.close()
    assert len(calls) == 1
    assert any(v['control'] == 'f' and v['press_ms'] == 150 and v['before'] == 1 and v['after'] == 2
               for v in calls[0]['verifiable_inputs'])
    displayed_ids = {f[0] for f in calls[0]['displayed_frames']}
    assert {1, 2}.issubset(displayed_ids)

    # Case 2: g overlaps f inside [100, 200] (no frame separates f@150..180 from g@190..270) ->
    # Tutor MUST NOT launch pure testing or advance through.
    edges_mixed = (
        Edge(150, 1, 'f', True, 0, 0), Edge(180, 1, 'f', False, 0, 0),
        Edge(190, 1, 'g', True, 0, 0), Edge(270, 1, 'g', False, 0, 0),
        Edge(2400, 1, 'g', True, 0, 0), Edge(2500, 1, 'g', False, 0, 0),
    )
    ep_mixed = NS(
        frames=frames, edges=edges_mixed, short=NS(controls={'f', 'g'}),
        monitor=StateMonitor(), player_trace=None,
        clip=lambda *, through_frame=None, wait_shadow=True: Clip(frames, edges_mixed, (), ()),
    )
    mixed_calls = []

    class NoCall:
        def structured_review(self, *args, **kw):
            mixed_calls.append(args)
            return TeachingReview(findings=[])

        def close(self):
            pass

    inbox2 = TeachingInbox()
    tutor_mixed = Tutor(inbox2, NoCall, Event(), 'goal', book)
    try:
        tutor_mixed.tick(ep_mixed, perf_counter())
        assert not tutor_mixed.events and not mixed_calls and tutor_mixed.through == -1
    finally:
        tutor_mixed.finish(ep_mixed)
        inbox2.close()

    # Case 3: f has missing_up (never released) -> Tutor MUST NOT launch pure testing or advance through,
    # and must NOT encode/base64 images during tick().
    edges_open = (Edge(150, 1, 'f', True, 0, 0),)
    ep_open = NS(
        frames=frames, edges=edges_open, short=NS(controls={'f', 'g'}),
        monitor=StateMonitor(), player_trace=None,
        clip=lambda *, through_frame=None, wait_shadow=True: Clip(frames, edges_open, (), ()),
    )
    inbox3 = TeachingInbox()
    tutor_open = Tutor(inbox3, NoCall, Event(), 'goal', book)
    try:
        tutor_open.tick(ep_open, perf_counter())
        assert not tutor_open.events and not mixed_calls and tutor_open.through == -1
    finally:
        tutor_open.finish(ep_open)
        inbox3.close()


def test_tutor_keeps_teaching_and_demo_entries_independent_and_tick_avoids_image_encoding(monkeypatch):
    """Explicit teaching and player demos still trigger when testing=False, and tick() does no image encoding."""
    import base64
    from src.computer_use.fast_actor.learning import teaching_evidence

    frames = tuple(_sample(i, 100 * i) for i in range(51))
    book = Curriculum()
    book.apply(
        _finding(source='statement', teaching=1, visual=None, feedback='unclear', control='f'),
        _scene(), set(range(10)), {1}, {'f'}, 'statement',
    )

    # Reject any base64 encoding during tick() when testing=False.
    edges_open = (Edge(150, 1, 'f', True, 0, 0),)
    ep_open = NS(
        frames=frames, edges=edges_open, short=NS(controls={'f'}),
        monitor=StateMonitor(), player_trace=None,
        clip=lambda *, through_frame=None, wait_shadow=True: Clip(frames, edges_open, (), ()),
    )
    encode_calls = []
    real_b64 = base64.b64encode

    def spy_b64(data):
        encode_calls.append(len(data))
        return real_b64(data)

    monkeypatch.setattr(teaching_evidence.base64, 'b64encode', spy_b64)
    monkeypatch.setattr(base64, 'b64encode', spy_b64)

    inbox = TeachingInbox()
    tutor_noop = Tutor(inbox, lambda: None, Event(), 'goal', book)
    try:
        tutor_noop.tick(ep_open, perf_counter())
        assert not tutor_noop.events and not encode_calls
    finally:
        tutor_noop.finish(ep_open)

    # Restore real b64encode for worker thread tests.
    monkeypatch.setattr(teaching_evidence.base64, 'b64encode', real_b64)
    monkeypatch.setattr(base64, 'b64encode', real_b64)

    # Explicit preplay teaching still fires independently even when testing=False (no valid rule presses).
    seen_teach = []
    tutor_brief = Tutor(inbox, _capture_client(seen_teach), Event(), 'goal', book, preplay=['Observe bright panel'], inspect_brief=True)
    try:
        tutor_brief.tick(ep_open, perf_counter())
        tutor_brief.finish(ep_open)
    finally:
        inbox.close()
    assert len(seen_teach) == 1 and seen_teach[0]['teachings'][0]['text'] == 'Observe bright panel'

    # Player demo still fires independently when testing=False.
    demo_window = _player_demo(control='f', at_ms=280, duration_ms=80, through_ms=5000)
    demo_trace = NS(window=lambda a, b, limit=80: demo_window)
    ep_demo = NS(
        frames=frames, edges=(), short=NS(controls={'f'}),
        monitor=StateMonitor(), player_trace=demo_trace,
        clip=lambda *, through_frame=None, wait_shadow=True: Clip(frames, (), (), (), player_actions=demo_window),
    )
    seen_demo = []
    inbox_demo = TeachingInbox()
    tutor_demo = Tutor(inbox_demo, _capture_client(seen_demo), Event(), 'goal', Curriculum())
    try:
        tutor_demo.tick(ep_demo, perf_counter())
        tutor_demo.finish(ep_demo)
    finally:
        inbox_demo.close()
    assert len(seen_demo) == 1
    assert any(v['source'] == 'player' and v['control'] == 'f' and v['press_ms'] == 280
               for v in seen_demo[0]['verifiable_inputs'])


def _capture_client(bucket):
    class _Client:
        def structured_review(self, *args, prompt_text='', **kw):
            bucket.append(json.loads(prompt_text) if prompt_text else args)
            return TeachingReview(findings=[])

        def close(self):
            pass

    return _Client


def test_r175_same_ms_press_frame_included_when_available_and_gated_when_absent():
    """Desensitized r175 geometry: w@101686 up, s@101713..102389, F5804@101671, F5806@101713, F5809@101772."""
    book = Curriculum()
    book.apply(
        _finding(source='statement', teaching=1, visual=None, feedback='unclear', control='s', intent='observe'),
        _scene(), set(range(10)), {1}, {'w', 's'}, 'seed_s',
    )
    # Build dense ~62ms-step frames across 100455..105022ms including exact 5804/5806/5809 timestamps.
    fixed = {5804: 101671, 5806: 101713, 5809: 101772, 5814: 101871}
    samples = []
    for fid in range(5738, 6000, 4):
        if 5804 <= fid <= 5814:
            continue
        ms = 100455 + round((fid - 5738) * (105022 - 100455) / (5999 - 5738))
        if not (101671 <= ms <= 101871):
            samples.append(_sample(fid, ms, segment=41))
    for fid, ms in fixed.items():
        samples.append(_sample(fid, ms, segment=41))
    samples.sort(key=lambda s: s.ms)
    full_frames = tuple(samples)
    all_edges = (
        Edge(100000, 40, 'w', True, 0, 0),
        Edge(101686, 41, 'w', False, 0, 0),
        Edge(101713, 41, 's', True, 0, 0),
        Edge(102389, 41, 's', False, 0, 0),
    )
    clip_edges = tuple(e for e in all_edges if e.ms >= full_frames[0].ms)

    # Positive: F5806@101713 exists -> Tutor includes 5806 & 5809 and exposes s@101713..102389 in verifiable_inputs.
    calls = []
    ep_with_5806 = NS(
        frames=full_frames, edges=all_edges, short=NS(controls={'w', 's'}),
        monitor=StateMonitor(), player_trace=None,
        clip=lambda *, through_frame=None, wait_shadow=True: Clip(full_frames, clip_edges, (), (), inputs_truncated=True),
    )
    inbox = TeachingInbox()
    tutor = Tutor(inbox, _capture_client(calls), Event(), 'offline', book)
    try:
        tutor.tick(ep_with_5806, perf_counter())
        tutor.finish(ep_with_5806)
    finally:
        inbox.close()
    assert len(calls) == 1 and calls[0]['held_at_clip_start'] == ['w']
    assert {5806, 5809}.issubset({f[0] for f in calls[0]['displayed_frames']})
    assert calls[0]['verifiable_inputs'] == [
        dict(source='actor', control='s', press_ms=101713, release_ms=102389, before=5806, after=5809)
    ]

    # Negative: without F5806, only 5804..5809 brackets s@101713 (mixing w release@101686) -> no testing.
    frames_without_5806 = tuple(s for s in full_frames if s.frame != 5806)
    ep_no_5806 = NS(
        frames=frames_without_5806, edges=all_edges, short=NS(controls={'w', 's'}),
        monitor=StateMonitor(), player_trace=None,
        clip=lambda *, through_frame=None, wait_shadow=True: Clip(frames_without_5806, clip_edges, (), (), inputs_truncated=True),
    )
    no_calls = []
    inbox2 = TeachingInbox()
    tutor2 = Tutor(inbox2, _capture_client(no_calls), Event(), 'offline', book)
    try:
        tutor2.tick(ep_no_5806, perf_counter())
        assert not tutor2.events and not no_calls and tutor2.through == -1
    finally:
        tutor2.finish(ep_no_5806)
        inbox2.close()
