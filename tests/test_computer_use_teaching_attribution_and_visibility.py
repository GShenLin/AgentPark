"""Positive and negative tests for camera-motion attribution, older-rule visibility, and mature selection."""
import base64
from dataclasses import replace
import json
from threading import Event
from time import perf_counter
from types import SimpleNamespace as NS

import pytest

from src.player_teaching import TeachingInbox
from src.computer_use.fast_actor.learning import teaching_evidence
from src.computer_use.fast_actor.learning.archive import Journal
from src.computer_use.fast_actor.learning.recording import Clip, Edge
from src.computer_use.fast_actor.learning.teaching import Curriculum, Observation, TeachingReview, verifiable_inputs
from src.computer_use.fast_actor.learning.teaching_evidence import select_teaching_frames
from src.computer_use.fast_actor.learning.tutor import Tutor
from src.computer_use.realtime.learned_state import StateCue, StateMonitor
from src.computer_use.realtime.visual_pattern import Rectangle
from tests.test_computer_use_teaching_isolation import _finding, _player_demo, _sample, _scene


def _press(ms: int, key: str = 'f', duration: int = 15):
    return (Edge(ms, 1, key, True, 0, 0), Edge(ms + duration, 1, key, False, 0, 0))


@pytest.mark.parametrize('pan_ms,dx,dy', [(None, 0, 0), (140, 90, 0), (710, -90, 0), (290, 0, 0)])
def test_outside_or_zero_camera_motion_preserves_clean_verification(pan_ms, dx, dy):
    scene = _scene()
    shown = set(range(10))
    controls = {'f', 'move_relative'}
    book = Curriculum()
    book.apply(_finding(), replace(scene, player_actions=_player_demo()), shown, set(), controls, 'demo')
    edges = [Edge(250, 1, 'f', True, 0, 0), Edge(345, 1, 'f', False, 0, 0)]
    if pan_ms is not None:
        edges.append(Edge(pan_ms, 1, 'move_relative', False, dx, dy))
    clip = replace(scene, inputs=tuple(sorted(edges, key=lambda e: e.ms)))
    row, = book.apply(_finding(prior=1, source='actor'), clip, shown, set(), controls, 'rep')
    assert row['status'] == 'verified' and row['actual_press_ms'] == 250 and book.rules[0].verified
    assert len(verifiable_inputs(clip, shown, controls)) == 1


@pytest.mark.parametrize('dx,dy', [(90, 0), (0, -25)])
def test_nonzero_actor_camera_motion_in_window_blocks_support_contradiction_and_player_cue(dx, dy):
    scene = _scene()
    shown = set(range(10))
    controls = {'f', 'move_relative'}
    demo = replace(scene, player_actions=_player_demo())
    tap = (Edge(250, 1, 'f', True, 0, 0), Edge(345, 1, 'f', False, 0, 0))
    pan = Edge(290, 1, 'move_relative', False, dx, dy)

    # 1. Actor support with in-window camera pan cannot verify or arm StateMonitor.
    book = Curriculum()
    book.apply(_finding(), demo, shown, set(), controls, 'demo')
    mixed_actor = replace(scene, inputs=tuple(sorted((*tap, pan), key=lambda e: e.ms)))
    r_sup, = book.apply(_finding(prior=1, source='actor', feedback='support'), mixed_actor, shown, set(), controls, 'sup')
    assert r_sup['status'] == 'rejected' and r_sup['reason'] == 'actor_pointer_motion'
    assert r_sup['press_seen'] is True and r_sup['attributable'] is False and r_sup['concludable'] is False
    assert r_sup['actual_press_ms'] is None and not book.rules[0].verified
    assert verifiable_inputs(mixed_actor, shown, controls) == []
    monitor = StateMonitor()
    monitor.install(book.rules)
    for i in (1, 2):
        monitor.observe(scene.samples[i].decode(), i, 1)
    assert monitor.entries == {}

    # 2. Actor contradiction with in-window camera pan cannot revoke verified status.
    book.apply(_finding(prior=1, source='actor'), replace(scene, inputs=tap), shown, set(), controls, 'clean_rep')
    assert book.rules[0].verified
    r_con, = book.apply(_finding(prior=1, source='actor', feedback='contradict'), mixed_actor, shown, set(), controls, 'con')
    assert r_con['status'] == 'rejected' and r_con['reason'] == 'actor_pointer_motion'
    assert book.rules[0].verified

    # 3. Player press combined with in-window Actor camera pan cannot install a cue.
    p_book = Curriculum()
    mixed_player = replace(demo, inputs=(pan,))
    r_pl, = p_book.apply(_finding(source='player'), mixed_player, shown, set(), controls, 'pl')
    assert r_pl['status'] == 'rejected' and r_pl['reason'] == 'actor_pointer_motion'
    assert not p_book.rules

    # 4. Explicit teaching with camera-confounded clip is still preserved as explicit_teaching (no cue).
    t_book = Curriculum()
    r_teach, = t_book.apply(
        _finding(teaching=1, source='actor', feedback='support'), mixed_actor, shown, {1}, controls, 'teach',
    )
    assert r_teach['status'] == 'hypothesis' and r_teach['evidence_kind'] == 'explicit_teaching'
    assert r_teach['actual_press_ms'] is None and 'actor_pointer_motion' in r_teach['input_issues']
    assert t_book.rules[0].cue is None


def test_camera_motion_separable_by_tighter_frames_is_preserved_while_in_press_motion_blocks_testing():
    samples = tuple(_sample(i, i * 100) for i in range(51))
    book = Curriculum()
    book.apply(
        _finding(source='statement', teaching=1, visual=None, feedback='unclear', control='f'),
        _scene(), set(range(10)), {1}, {'f'}, 'seed',
    )

    # Case A: camera pan at 155ms inside f@150..165 -> cannot be separated -> no pure testing, through stays -1.
    mixed_edges = (*_press(150, 'f'), Edge(155, 1, 'move_relative', False, 90, 0))
    ep_mixed = NS(
        frames=samples, edges=mixed_edges, short=NS(controls={'f', 'move_relative'}),
        monitor=StateMonitor(), player_trace=None,
        clip=lambda *, through_frame=None, wait_shadow=True: Clip(samples, mixed_edges, (), ()),
    )
    seen_mixed = []

    class NoCall:
        def structured_review(self, *args, **kw):
            seen_mixed.append(args)
            return TeachingReview(findings=[])

        def close(self): pass

    inbox = TeachingInbox()
    t1 = Tutor(inbox, NoCall, Event(), 'goal', book)
    try:
        t1.tick(ep_mixed, perf_counter())
        assert not t1.events and not seen_mixed and t1.through == -1
    finally:
        t1.finish(ep_mixed)
        inbox.close()

    # Case B: camera pan at 400ms (inside baseline 0..500ms, outside tight 100..200ms) ->
    # select_teaching_frames adds frames 1 and 2 and preserves clean f@150..165.
    sep_edges = (*_press(150, 'f'), Edge(400, 1, 'move_relative', False, 90, 0))
    sep_clip = Clip(samples, sep_edges, (), ())
    selected = select_teaching_frames(sep_clip, tracked_controls={'f'}, controls={'f', 'move_relative'})
    shown = {s.frame for s in selected}
    assert {1, 2}.issubset(shown)
    assert verifiable_inputs(sep_clip, shown, {'f'}) == [
        dict(source='actor', control='f', press_ms=150, release_ms=165, before=1, after=2)
    ]


def test_older_and_one_to_many_rules_are_shown_constrained_and_unshown_prior_is_rejected():
    """Rules outside [-12:] matching clip controls (incl. 1-to-many) are shown; unshown priors are rejected."""
    scene = _scene()
    shown10 = set(range(10))
    book = Curriculum()
    for i in range(14):
        ctrl = 'f' if i in (0, 13) else 'g'  # Rule #1 (outside [-12:]) AND Rule #14 both bind 'f'.
        book.apply(
            _finding(control=ctrl, source='statement', teaching=1, feedback='unclear', visual=None,
                     hypothesis=f'Rule {i+1} hypothesis'),
            scene, shown10, {1}, {'f', 'g'}, f'seed_{i}',
        )
    assert len(book.rules) == 14

    # Direct apply() rejects a prior that was not in visible_priors.
    tap_clip = replace(scene, inputs=(Edge(250, 1, 'f', True, 0, 0), Edge(345, 1, 'f', False, 0, 0)))
    unshown_row, = book.apply(
        _finding(prior=1, source='actor', feedback='support'),
        tap_clip, shown10, set(), {'f', 'g'}, 'unshown_try', visible_priors={14},
    )
    assert unshown_row['status'] == 'rejected' and unshown_row['reason'] == 'unshown_prior' and unshown_row['rule'] == 1

    # Tutor.tick + review_teaching on a clip with f@150..165 MUST show BOTH Rule #1 and Rule #14
    # with original IDs and constrain prior enum to exact shown_priors.
    samples = tuple(_sample(i, i * 100) for i in range(51))
    edges = _press(150, 'f')
    clip = Clip(samples, edges, (), ())
    captured = []

    class Capture:
        def structured_review(self, name, model, *args, prompt_text, constrain, **kw):
            payload = json.loads(prompt_text)
            schema = model.model_json_schema()
            constrain(schema)
            prior_branches = schema['$defs']['Finding']['properties']['prior']['anyOf']
            int_enum = next(b['enum'] for b in prior_branches if b.get('type') == 'integer')
            captured.append(dict(payload=payload, prior_enum=int_enum))
            return TeachingReview(findings=[])

        def close(self): pass

    ep = NS(frames=samples, edges=edges, short=NS(controls={'f', 'g'}),
            monitor=StateMonitor(), player_trace=None, clip=lambda *, through_frame=None, wait_shadow=True: clip)
    inbox = TeachingInbox()
    tutor = Tutor(inbox, Capture, Event(), 'goal', book)
    try:
        tutor.tick(ep, perf_counter())
        tutor.finish(ep)
    finally:
        inbox.close()

    assert len(captured) == 1
    visible_ids = [r['id'] for r in captured[0]['payload']['known_mechanics']]
    assert 1 in visible_ids and 14 in visible_ids
    assert captured[0]['prior_enum'] == sorted(visible_ids)
    assert all(r['protocol_status'] == 'unverified_draft' for r in captured[0]['payload']['known_mechanics'])


def test_mature_verifiable_press_is_not_evicted_by_immature_recent_presses(monkeypatch):
    """Exact mature_vs_recent scenario: mature f@150..165 survives two immature f@4705/4765 presses."""
    samples = tuple(_sample(i, i * 25) for i in range(201))  # 0..5000ms
    edges = (*_press(150, 'f'), *_press(220, 'g'), *_press(4705, 'f'), *_press(4765, 'f'),
             *_press(4825, 'g'), *_press(4905, 'g'))
    clip = Clip(samples, edges, (), ())
    book = Curriculum()
    book.apply(
        _finding(source='statement', teaching=1, visual=None, feedback='unclear', control='f'),
        _scene(), set(range(10)), {1}, {'f', 'g'}, 'seed',
    )

    sent = {s.frame for s in select_teaching_frames(clip, tracked_controls={'f'}, controls={'f', 'g'})}
    mature_sel = verifiable_inputs(clip, sent, {'f'}, max_press_ms=4650)
    assert mature_sel == [dict(source='actor', control='f', press_ms=150, release_ms=165, before=6, after=7)]

    calls = []

    class Capture:
        def structured_review(self, *args, prompt_text, **kw):
            calls.append(json.loads(prompt_text))
            return TeachingReview(findings=[])

        def close(self): pass

    ep = NS(frames=samples, edges=edges, short=NS(controls={'f', 'g'}),
            monitor=StateMonitor(), player_trace=None, clip=lambda *, through_frame=None, wait_shadow=True: clip)
    inbox = TeachingInbox()
    tutor = Tutor(inbox, Capture, Event(), 'goal', book)
    try:
        tutor.tick(ep, perf_counter())
        tutor.finish(ep)
    finally:
        inbox.close()
    assert tutor.through == 200 and len(calls) == 1
    assert any(v['control'] == 'f' and v['press_ms'] == 150 and v['before'] == 6 and v['after'] == 7
               for v in calls[0]['verifiable_inputs'])

    # Negative: immature-only clip does not trigger pure testing and does not encode images in tick().
    immature_edges = (*_press(4705, 'f'), *_press(4765, 'f'))
    ep_imm = NS(frames=samples, edges=immature_edges, short=NS(controls={'f', 'g'}),
                monitor=StateMonitor(), player_trace=None,
                clip=lambda *, through_frame=None, wait_shadow=True: Clip(samples, immature_edges, (), ()))
    enc = []
    real_b64 = base64.b64encode
    monkeypatch.setattr(teaching_evidence.base64, 'b64encode', lambda b: (enc.append(len(b)), real_b64(b))[1])
    inbox2 = TeachingInbox()
    t2 = Tutor(inbox2, Capture, Event(), 'goal', book)
    try:
        t2.tick(ep_imm, perf_counter())
        assert not t2.events and t2.through == -1 and not enc
    finally:
        t2.finish(ep_imm)
        inbox2.close()


def _probe_monitor(book, frame_bgr):
    monitor = StateMonitor()
    monitor.install(book.rules)
    monitor.observe(frame_bgr, 1, 1)
    unavailable = monitor.observe(frame_bgr, 2, 1)
    return dict(entries=dict(monitor.entries), unavailable=set(unavailable))


@pytest.mark.parametrize('intent', ['prefer', 'avoid'])
def test_legacy_press_only_archive_never_promotes_and_mixed_new_evidence_lifecycle(intent):
    """Legacy press-only records (no legacy statement) never verify or arm StateMonitor, even after roundtrip;
    two new clean replications independently confirm, contradict, and re-confirm while protocol stays legacy_unverified."""
    scene = _scene()
    shown = set(range(10))
    controls = {'f'}
    active_bgr = scene.samples[2].decode()
    cue = StateCue.learn(Rectangle(left=100, right=500, top=100, bottom=500), active_bgr, scene.samples[6].decode())

    # Legacy C10-format rule: ONLY legacy press rows (no legacy statement at all!), matched=True, support, cue set.
    legacy_press_only = {
        'pending_teachings': [],
        'rules': [dict(
            number=1, hypothesis='Active panel marks response window',
            experiment='Overwritten C10 experiment 2', criterion='Overwritten C10 criterion 2',
            intent=intent, control='f', cue=cue.model_dump(), sources=['player', 'actor'],
            evidence=[
                dict(clip='old_demo', source='player', before=2, after=6, actual_press_ms=280,
                     feedback='support', evidence='Legacy demo press', state_matched=True),
                dict(clip='old_actor', source='actor', before=2, after=6, actual_press_ms=250,
                     feedback='support', evidence='Legacy actor press (indistinguishable clean/zero/missing)',
                     state_matched=True),
            ],
        )],
    }

    old = Curriculum.model_validate_json(json.dumps(legacy_press_only))
    d_old = old.describe()[0]
    assert not d_old['verified'] and d_old['evidence_status'] == 'unverified_only'
    assert d_old['protocol_status'] == 'legacy_unverified' and d_old['latest_isolated'] is None
    assert d_old['evidence_counts'] == dict(
        explicit_teaching=0, isolated_input=0, matched_support=0, isolated_contradict=0, unverified_observation=2)
    assert d_old['experiment'] == 'Overwritten C10 experiment 2' and old.rules[0].evidence[1].actual_press_ms == 250
    assert _probe_monitor(old, active_bgr) == dict(entries={}, unavailable=set())

    # Journal & JSON roundtrip of legacy archive must NOT launder legacy rows into trusted isolated_input.
    journal = Journal(application='offline', latest=0, plan=None, reviews=[], references=[], curriculum=old)
    restored = Journal.model_validate_json(journal.model_dump_json()).curriculum
    assert restored.describe() == old.describe() and _probe_monitor(restored, active_bgr) == dict(entries={}, unavailable=set())

    # Mixed old + new: 1 legacy press + 1 new clean actor replication is NOT enough to verify.
    tap_clip = replace(scene, inputs=(Edge(250, 1, 'f', True, 0, 0), Edge(345, 1, 'f', False, 0, 0)))
    r1, = restored.apply(_finding(prior=1, intent=intent, source='actor', visual=None), tap_clip, shown, set(), controls, 'new_1')
    assert r1['status'] == 'hypothesis' and not restored.rules[0].verified
    assert restored.describe()[0]['protocol_status'] == 'legacy_unverified'
    assert _probe_monitor(restored, active_bgr) == dict(entries={}, unavailable=set())

    # 2nd new clean actor replication independently confirms mechanism while keeping protocol_status='legacy_unverified'.
    r2, = restored.apply(_finding(prior=1, intent=intent, source='actor', visual=None), tap_clip, shown, set(), controls, 'new_2')
    assert r2['status'] == 'verified' and restored.rules[0].verified
    d2 = restored.describe()[0]
    assert d2['protocol_status'] == 'legacy_unverified' and d2['evidence_status'] == 'verified'
    assert d2['evidence_counts']['isolated_input'] == 2 and d2['evidence_counts']['unverified_observation'] == 2
    assert d2['latest_isolated']['actual_release_ms'] == 345 and d2['latest_isolated']['input_verified'] is True
    expected_mon = dict(entries={1: 'f'}, unavailable=set()) if intent == 'prefer' else dict(entries={}, unavailable={'f'})
    assert _probe_monitor(restored, active_bgr) == expected_mon

    # Mixed Journal roundtrip preserves both legacy unverified rows and new verified rows identically.
    mixed_j = Journal(application='offline', latest=1, plan=None, reviews=[], references=[], curriculum=restored)
    mixed_reread = Journal.model_validate_json(mixed_j.model_dump_json()).curriculum
    assert mixed_reread.describe() == restored.describe() and _probe_monitor(mixed_reread, active_bgr) == expected_mon

    # New clean contradiction revokes verification; two further clean replications re-confirm it.
    rc, = mixed_reread.apply(
        _finding(prior=1, intent=intent, source='actor', feedback='contradict', visual=None),
        tap_clip, shown, set(), controls, 'new_contra',
    )
    assert rc['feedback'] == 'contradict' and not mixed_reread.rules[0].verified
    assert mixed_reread.describe()[0]['evidence_status'] == 'contradicted'
    assert mixed_reread.describe()[0]['protocol_status'] == 'legacy_unverified'
    assert _probe_monitor(mixed_reread, active_bgr) == dict(entries={}, unavailable=set())

    mixed_reread.apply(_finding(prior=1, intent=intent, source='actor', visual=None), tap_clip, shown, set(), controls, 're_1')
    assert not mixed_reread.rules[0].verified
    mixed_reread.apply(_finding(prior=1, intent=intent, source='actor', visual=None), tap_clip, shown, set(), controls, 're_2')
    assert mixed_reread.rules[0].verified and mixed_reread.describe()[0]['protocol_status'] == 'legacy_unverified'
    assert _probe_monitor(mixed_reread, active_bgr) == expected_mon


def test_pure_new_teaching_demo_actor_roundtrip_and_degenerate_credential_rejection():
    """Pure new chain reaches protocol_status='verified' across Journal roundtrip; degenerate credentials fail."""
    scene = _scene()
    shown = set(range(10))
    controls = {'f'}
    demo_clip = replace(scene, player_actions=_player_demo())
    tap_clip = replace(scene, inputs=(Edge(250, 1, 'f', True, 0, 0), Edge(345, 1, 'f', False, 0, 0)))

    book = Curriculum()
    book.apply(_finding(teaching=0, reported_claim='bright panel', source='statement', before=0, after=9,
                        feedback='unclear', visual=None), scene, shown, {0}, controls, 'brief_0', brief='User says bright panel')
    book.apply(_finding(prior=1, teaching=-1, source='player', feedback='support'),
               demo_clip, shown, {-1}, controls, 'demo_neg1')
    book.apply(_finding(prior=1, source='actor', feedback='support', visual=None),
               tap_clip, shown, set(), controls, 'actor_clean')
    j = Journal(application='offline', latest=0, plan=None, reviews=[], references=[], curriculum=book)
    reread = Journal.model_validate_json(j.model_dump_json()).curriculum
    d = reread.describe()[0]
    assert d['verified'] is True and d['protocol_status'] == 'verified'
    assert reread.rules[0].evidence[0].teaching_id == 0 and reread.rules[0].evidence[1].teaching_id == -1
    assert reread.rules[0].evidence[1].actual_release_ms == 360 and reread.rules[0].evidence[2].actual_release_ms == 345

    # Degenerate Observation with input_verified=True but missing or zero release_ms is NOT has_verified_input.
    deg_none = Observation(clip='x', source='actor', before=2, after=6, actual_press_ms=250,
                           feedback='support', evidence='e', state_matched=True, input_verified=True, actual_release_ms=None)
    deg_zero = Observation(clip='y', source='actor', before=2, after=6, actual_press_ms=250,
                           feedback='support', evidence='e', state_matched=True, input_verified=True, actual_release_ms=250)
    assert not deg_none.has_verified_input and deg_none.evidence_kind == 'unverified_observation'
    assert not deg_zero.has_verified_input and deg_zero.evidence_kind == 'unverified_observation'
