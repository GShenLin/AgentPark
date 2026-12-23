"""Bidirectional tests for teaching epistemic boundaries, rule protection, and read-only retrieval."""
from dataclasses import replace
import json
from threading import Event
from time import perf_counter
from types import SimpleNamespace as NS

import cv2
import numpy as np

from src.player_teaching import TeachingInbox
from src.computer_use.fast_actor.learning.recording import Clip, Edge, Sample
from src.computer_use.fast_actor.learning.teaching import (
    Curriculum, Finding, TeachingReview, isolate, verifiable_inputs,
)
from src.computer_use.fast_actor.learning.tutor import Tutor
from src.computer_use.realtime.learned_state import StateMonitor
from src.computer_use.realtime.trajectory import Motion


def _sample(frame: int, ms: int, *, active: bool = True, segment: int = 1, policy: int = 1, obscured: bool = False):
    image = np.zeros((120, 160, 3), np.uint8)
    image[12:60, 16:80] = 242 if active else 20
    jpeg = cv2.imencode('.jpg', image)[1].tobytes()
    return Sample(frame, ms, policy, jpeg, None, None, Motion(), segment, obscured)


def _scene(count: int = 10, *, step_ms: int = 100, active_until: int = 5):
    return Clip(tuple(_sample(i, i * step_ms, active=(i < active_until)) for i in range(count)), (), (), ())


def _finding(**kwargs):
    base = dict(
        reported_claim=None, prior=None, teaching=None,
        hypothesis='Active panel signals a responsive control window',
        experiment='Press the control once in isolation when the panel is active',
        criterion='Visible confirmation occurs only on an isolated press in the active state',
        intent='prefer', control='f', source='player', before=2, after=6,
        feedback='support', evidence='Isolated input produced the expected response',
        visual=dict(active=2, clear=6, box=dict(left=100, right=500, top=100, bottom=500)),
    )
    return TeachingReview(findings=[Finding(**dict(base, **kwargs))])


def _player_demo(control: str = 'f', at_ms: int = 280, duration_ms: int = 80, through_ms: int = 900):
    return dict(
        source='player', from_ms=0, through_ms=through_ms, frame_ms=through_ms, incomplete=False, omitted=0,
        actions=[dict(control=control, at_ms=at_ms, duration_ms=duration_ms, continued=False, held=False)],
    )


def _legacy_obs(clip: str, source: str, before: int, after: int, press_ms, feedback: str, evidence: str):
    return dict(clip=clip, source=source, before=before, after=after,
                actual_press_ms=press_ms, feedback=feedback, evidence=evidence, state_matched=False)


def test_unmatched_post_release_review_preserves_rule_and_records_rejection():
    """Desensitized r173 replay: control released before [before, after] must not overwrite rule protocol or cue."""
    book = Curriculum()
    row, = book.apply(
        _finding(
            teaching=1, source='statement', intent='observe', control='d', before=0, after=9,
            feedback='unclear', visual=None,
            hypothesis='Lateral dodge avoids repeated forward pressure',
            experiment='Test isolated lateral input before repeated pressure',
            criterion='Clean lateral displacement avoids damage',
        ),
        _scene(), set(range(10)), {1}, {'w', 'a', 's', 'd'}, 'seed',
    )
    assert row['status'] == 'hypothesis'
    original = book.rules[0]

    # Desensitized r173 timeline: d released at 65699ms, w at 66919ms; cited 3814->3827 (67400..67632ms) has no d press.
    samples = (
        _sample(3629, 64282, active=True, segment=19),
        _sample(3738, 66116, active=True, segment=19),
        _sample(3814, 67400, active=True, segment=19),
        _sample(3827, 67632, active=False, segment=19),
        _sample(3858, 68149, active=False, segment=19),
        _sample(3886, 68616, active=False, segment=19),
        _sample(3968, 70000, active=False, segment=19),
        _sample(3984, 70267, active=False, segment=19),
    )
    edges = (
        Edge(65699, 25, 'd', False, 0, 0), Edge(66919, 25, 'w', False, 0, 0),
        Edge(68268, 26, 'a', True, 0, 0), Edge(69669, 26, 'a', False, 0, 0),
        Edge(70115, 27, 's', True, 0, 0),
    )
    clip = Clip(samples, edges, (), (), inputs_truncated=True)
    shown = {s.frame for s in samples}
    controls = {'w', 'a', 's', 'd'}
    held_before = frozenset({'d', 'w'})

    verifiable = verifiable_inputs(clip, shown, controls, held_before=held_before)
    # Only 'a' has a complete, isolated press-release window inside this clip; 's' lacks a release (missing_up)
    # and 'd'/'w' only released prior holds.
    assert [v['control'] for v in verifiable] == ['a']

    rejected, = book.apply(
        _finding(
            prior=1, teaching=None, source='actor', intent='observe', control='d',
            before=3814, after=3827, feedback='unclear',
            experiment='Compare wall-adjacent frames 3814 and 3827 while holding d',
            criterion='No lateral motion proves obstacle blocks movement',
            evidence='Claimed d was still held during 3814-3827 despite release at 65699ms',
            visual=dict(active=3814, clear=3827, box=dict(left=100, right=500, top=100, bottom=500)),
        ),
        clip, shown, set(), controls, 'clip_r173', held_before=held_before,
    )
    assert rejected['status'] == 'rejected' and rejected['reason'] == 'no_isolated_input'
    assert rejected['rule'] == 1 and rejected['actual_press_ms'] is None and rejected['state_matched'] is False
    assert book.rules[0] == original
    assert book.describe()[0]['experiment'] == original.experiment
    assert book.describe()[0]['criterion'] == original.criterion
    assert book.describe()[0]['evidence_status'] == 'teaching_only'


def test_control_less_rule_rejects_control_hijack_even_with_isolated_press():
    """A control=None rule must never be hijacked to an arbitrary control (Rule #1 pattern)."""
    book = Curriculum()
    clip = _scene()
    row, = book.apply(
        _finding(
            teaching=1, source='statement', intent='observe', control=None, before=0, after=9,
            feedback='unclear', visual=None,
            hypothesis='Depleted resource causes immediate defensive failure',
            experiment='Observe impact outcomes when resource is empty vs available',
            criterion='Failure occurs only when resource is depleted',
        ),
        clip, set(range(10)), {1}, {'w', 'f'}, 'teach_1',
    )
    assert row['status'] == 'hypothesis'
    original = book.rules[0]

    walk_clip = replace(clip, inputs=(Edge(250, 1, 'w', True, 0, 0), Edge(450, 1, 'w', False, 0, 0)))
    rejected, = book.apply(
        _finding(
            prior=1, teaching=None, source='actor', intent='observe', control='w',
            before=2, after=6, feedback='support',
            experiment='Hold w continuously and verify forward travel toward stairs',
            criterion='Forward displacement proves traversal works',
            evidence='Isolated w press moved forward',
        ),
        walk_clip, set(range(10)), set(), {'w', 'f'}, 'walk_clip',
    )
    assert rejected['status'] == 'rejected' and rejected['reason'] == 'rule_identity_mismatch' and rejected['rule'] == 1
    assert book.rules[0] == original and book.rules[0].control is None


def test_held_before_and_unpaired_release_block_false_isolation():
    scene = _scene()
    probe = _finding(source='actor', control='d').findings[0]
    tap_d = replace(scene, inputs=(Edge(250, 1, 'd', True, 0, 0), Edge(350, 1, 'd', False, 0, 0)))

    assert isolate(tap_d, probe, 200, 600, held_before=frozenset({'w'})) is None
    assert verifiable_inputs(tap_d, set(range(10)), {'w', 'd'}, held_before=frozenset({'w'})) == []

    unpaired = replace(scene, inputs=(Edge(250, 1, 'd', True, 0, 0), Edge(350, 1, 'd', False, 0, 0),
                                      Edge(750, 1, 'w', False, 0, 0)))
    assert isolate(unpaired, probe, 200, 600) is None
    assert verifiable_inputs(unpaired, set(range(10)), {'w', 'd'}) == []

    released_before = replace(scene, inputs=(Edge(150, 1, 'w', False, 0, 0), Edge(250, 1, 'd', True, 0, 0),
                                             Edge(350, 1, 'd', False, 0, 0)))
    assert isolate(released_before, probe, 200, 600, held_before=frozenset({'w'})) == 250
    v = verifiable_inputs(released_before, set(range(10)), {'w', 'd'}, held_before=frozenset({'w'}))
    assert len(v) == 1 and v[0]['control'] == 'd' and v[0]['press_ms'] == 250


def test_detector_requires_isolated_supporting_input_matching_before_frame():
    book = Curriculum()
    scene = _scene()
    actor = replace(scene, inputs=(Edge(250, 1, 'f', True, 0, 0), Edge(345, 1, 'f', False, 0, 0)))

    r1, = book.apply(_finding(teaching=1, source='statement', before=0, after=9, feedback='unclear'),
                     scene, set(range(10)), {1}, {'f'}, 'stmt')
    assert r1['status'] == 'hypothesis' and 'detector_rejection' in r1 and book.rules[0].cue is None
    orig_exp, orig_cri = book.rules[0].experiment, book.rules[0].criterion

    r2, = book.apply(
        _finding(prior=1, source='actor', feedback='unclear', experiment='clip text', criterion='clip cri'),
        actor, set(range(10)), set(), {'f'}, 'iso_unclear',
    )
    assert r2['status'] == 'hypothesis' and r2['actual_press_ms'] == 250 and 'detector_rejection' in r2
    assert book.rules[0].cue is None and book.rules[0].experiment == orig_exp and book.rules[0].criterion == orig_cri

    actor_late = replace(scene, inputs=(Edge(750, 1, 'f', True, 0, 0), Edge(820, 1, 'f', False, 0, 0)))
    r3, = book.apply(_finding(prior=1, source='actor', before=7, after=9, feedback='support'),
                     actor_late, set(range(10)), set(), {'f'}, 'mismatch_before')
    assert r3['status'] == 'hypothesis' and 'detector_rejection' in r3 and book.rules[0].cue is None

    r4, = book.apply(
        _finding(prior=1, source='actor', before=2, after=6, feedback='support',
                 experiment='other text', criterion='other cri'),
        actor, set(range(10)), set(), {'f'}, 'valid_cue',
    )
    assert r4['status'] == 'hypothesis' and r4['state_matched'] is True and book.rules[0].cue is not None
    assert book.rules[0].experiment == orig_exp and book.rules[0].criterion == orig_cri


def test_teaching_then_isolated_support_verification_and_contradiction():
    """Bidirectional lifecycle: teaching -> isolated demo -> actor support -> unmatched ignored -> matched contradict."""
    book = Curriculum()
    scene = _scene()
    demo = replace(scene, player_actions=_player_demo())
    actor_active = replace(scene, inputs=(Edge(250, 1, 'f', True, 0, 0), Edge(345, 1, 'f', False, 0, 0)))
    actor_clear = replace(scene, inputs=(Edge(750, 1, 'f', True, 0, 0), Edge(845, 1, 'f', False, 0, 0)))

    book.apply(_finding(teaching=1, source='statement', before=0, after=9, feedback='unclear', visual=None),
               scene, set(range(10)), {1}, {'f'}, 't1')
    orig_exp, orig_cri = book.rules[0].experiment, book.rules[0].criterion
    assert book.rules[0].evidence_status == 'teaching_only' and not book.rules[0].verified

    r_demo, = book.apply(
        _finding(prior=1, source='player', feedback='support', experiment='demo text', criterion='demo cri'),
        demo, set(range(10)), set(), {'f'}, 'demo_1',
    )
    assert r_demo['state_matched'] is True and book.rules[0].cue is not None
    assert book.rules[0].experiment == orig_exp and book.rules[0].criterion == orig_cri
    assert book.rules[0].evidence_status == 'isolated_unverified'

    r_clear, = book.apply(_finding(prior=1, source='actor', before=7, after=9, feedback='support', visual=None),
                          actor_clear, set(range(10)), set(), {'f'}, 'actor_clear_sup')
    assert r_clear['state_matched'] is False and r_clear['feedback'] == 'unclear' and not book.rules[0].verified

    r_ver, = book.apply(_finding(prior=1, source='actor', before=2, after=6, feedback='support', visual=None),
                        actor_active, set(range(10)), set(), {'f'}, 'actor_active_sup')
    assert r_ver['status'] == 'verified' and book.rules[0].verified and book.rules[0].evidence_status == 'verified'
    assert book.rules[0].experiment == orig_exp and book.rules[0].criterion == orig_cri

    r_clear_contra, = book.apply(
        _finding(prior=1, source='actor', before=7, after=9, feedback='contradict', visual=None),
        actor_clear, set(range(10)), set(), {'f'}, 'actor_clear_contra',
    )
    assert r_clear_contra['state_matched'] is False and r_clear_contra['feedback'] == 'unclear'
    assert book.rules[0].verified

    r_contra, = book.apply(
        _finding(prior=1, source='actor', before=2, after=6, feedback='contradict', visual=None),
        actor_active, set(range(10)), set(), {'f'}, 'actor_active_contra',
    )
    assert r_contra['feedback'] == 'contradict' and r_contra['state_matched'] is True
    assert not book.rules[0].verified and book.rules[0].evidence_status == 'contradicted'


def test_tutor_gates_testing_on_isolated_press_and_carries_held_before_across_cutoff():
    """Tutor.tick skips overlapped presses, carries held_before across cutoff, and delivers verifiable_inputs."""
    book = Curriculum()
    book.apply(
        _finding(teaching=1, source='statement', control='d', intent='observe', before=0, after=9,
                 feedback='unclear', visual=None),
        _scene(), set(range(10)), {1}, {'w', 'd'}, 'seed',
    )
    frames = tuple(_sample(i, i * 600, active=(i < 6)) for i in range(12))  # 0..6600ms
    inbox = TeachingInbox()

    # Case A: d pressed while w held continuously from before window -> must not trigger testing.
    overlapped_edges = [Edge(100, 1, 'w', True, 0, 0), Edge(2000, 1, 'd', True, 0, 0), Edge(2200, 1, 'd', False, 0, 0)]
    overlapped_ep = NS(
        frames=list(frames), short=NS(controls={'w', 'd'}), edges=overlapped_edges,
        monitor=StateMonitor(), player_trace=None,
        clip=lambda *, through_frame=None, wait_shadow=True: Clip(frames, tuple(overlapped_edges), (), ()),
    )
    called = []

    class UnexpectedModel:
        def structured_review(self, *args, **kwargs):
            called.append(kwargs)
            return TeachingReview(findings=[])

        def close(self):
            pass

    tutor_skip = Tutor(inbox, UnexpectedModel, Event(), 'mission', book)
    try:
        tutor_skip.tick(overlapped_ep, perf_counter())
        assert not tutor_skip.events and not called
    finally:
        tutor_skip.finish(overlapped_ep)

    # Case B: w pressed before cutoff (frame 2 @ 1200ms) and released at 1500ms, followed by isolated d at 2600ms.
    later_edges = [
        Edge(100, 1, 'w', True, 0, 0), Edge(1500, 1, 'w', False, 0, 0),
        Edge(2600, 1, 'd', True, 0, 0), Edge(2800, 1, 'd', False, 0, 0),
    ]
    later_ep = NS(
        frames=list(frames), short=NS(controls={'w', 'd'}), edges=later_edges,
        monitor=StateMonitor(), player_trace=None,
        clip=lambda *, through_frame=None, wait_shadow=True: Clip(frames, tuple(later_edges), (), ()),
    )
    payloads = []

    class CapturingModel:
        def structured_review(self, name, contract, *args, prompt_text, **kwargs):
            payloads.append(json.loads(prompt_text))
            return TeachingReview(findings=[])

        def close(self):
            pass

    tutor_run = Tutor(inbox, CapturingModel, Event(), 'mission', book)
    tutor_run.through = 1  # Clip begins at frame 2 (1200ms), while w was pressed at 100ms.
    try:
        tutor_run.tick(later_ep, perf_counter())
        assert tutor_run.worker is not None
        tutor_run.worker.join(3)
        tutor_run.tick(later_ep, perf_counter())
        assert len(payloads) == 1
        p = payloads[0]
        assert p['held_at_clip_start'] == ['w']
        assert p['displayed_frames']
        assert any(v['source'] == 'actor' and v['control'] == 'd' and v['press_ms'] == 2600 for v in p['verifiable_inputs'])
        prompt_text = tutor_run.prompt(1)
        assert 'evidence_status' in prompt_text and 'teaching_only' in prompt_text
    finally:
        tutor_run.finish(later_ep)
        inbox.close()


def test_readonly_legacy_archive_distinguishes_evidence_statuses():
    """Legacy statements without per-row teaching proof stay unverified; indexed new teachings remain explicit."""
    legacy_payload = {
        'pending_teachings': [],
        'rules': [
            dict(
                number=1, hypothesis='Legacy rule with rule-level teaching source but unproven legacy statement rows',
                experiment='Legacy unverified experiment A', criterion='Legacy unverified criterion A',
                intent='observe', control='d', cue=None, sources=['teaching'],
                evidence=[
                    _legacy_obs('c1', 'statement', 1, 10, None, 'unclear', 'Legacy statement lacking per-row proof'),
                    _legacy_obs('c2', 'actor', 20, 30, None, 'unclear', 'Overlapping non-isolated observation'),
                    _legacy_obs('c3', 'actor', 40, 50, None, 'unclear', 'Post-release observation with no press'),
                ],
            ),
            dict(
                number=2, hypothesis='Legacy rule with isolated press plus unproven r172-style statement',
                experiment='Legacy unverified experiment B', criterion='Legacy unverified criterion B',
                intent='observe', control='d', cue=None, sources=['teaching', 'actor'],
                evidence=[
                    _legacy_obs('d1', 'statement', 1, 10, None, 'unclear', 'Legacy statement lacking per-row proof'),
                    _legacy_obs('d2', 'actor', 100, 115, 71940, 'support', 'Isolated press observed'),
                    _legacy_obs('d3', 'actor', 200, 210, None, 'unclear', 'Unverified trailing observation 1'),
                    _legacy_obs('d4', 'statement', 220, 230, None, 'unclear', 'No-teaching-id statement (r172 pattern)'),
                ],
            ),
            dict(
                number=3, hypothesis='Legacy rule without teaching source yet carrying statement rows (Rule 16/17 pattern)',
                experiment='Legacy unverified experiment C', criterion='Legacy unverified criterion C',
                intent='observe', control='s', cue=None, sources=['player', 'actor'],
                evidence=[
                    _legacy_obs('e1', 'statement', 10, 20, None, 'unclear', 'Statement row with no teaching source'),
                    _legacy_obs('e2', 'actor', 30, 40, None, 'unclear', 'No isolated press'),
                ],
            ),
        ],
    }

    r1, r2, r3 = Curriculum.model_validate_json(json.dumps(legacy_payload)).describe()
    assert not r1['verified'] and r1['sources'] == ['teaching']
    assert r1['evidence_status'] == 'unverified_only' and r1['protocol_status'] == 'legacy_unverified'
    assert r1['experiment'] == 'Legacy unverified experiment A' and r1['criterion'] == 'Legacy unverified criterion A'
    assert r1['latest_isolated'] is None and r1['evidence_counts'] == dict(
        explicit_teaching=0, isolated_input=0, matched_support=0, isolated_contradict=0, unverified_observation=3)
    assert [e['evidence_kind'] for e in r1['last']] == ['unverified_observation', 'unverified_observation']

    assert not r2['verified'] and r2['sources'] == ['teaching', 'actor']
    assert r2['evidence_status'] == 'unverified_only' and r2['protocol_status'] == 'legacy_unverified'
    assert r2['evidence_counts'] == dict(
        explicit_teaching=0, isolated_input=0, matched_support=0, isolated_contradict=0, unverified_observation=4)
    assert r2['latest_isolated'] is None
    assert [e['evidence_kind'] for e in r2['last']] == ['unverified_observation', 'unverified_observation']
    # Raw legacy press timestamp remains preserved and queryable on the observation itself.
    loaded_legacy = Curriculum.model_validate_json(json.dumps(legacy_payload))
    assert loaded_legacy.rules[1].evidence[1].actual_press_ms == 71940
    assert loaded_legacy.rules[1].evidence[1].input_verified is False

    assert not r3['verified'] and 'teaching' not in r3['sources']
    assert r3['evidence_status'] == 'unverified_only' and r3['protocol_status'] == 'legacy_unverified'
    assert r3['evidence_counts']['explicit_teaching'] == 0 and r3['evidence_counts']['unverified_observation'] == 2

    fresh, scene = Curriculum(), _scene()
    row, = fresh.apply(_finding(teaching=7, source='statement', before=0, after=9, feedback='unclear', visual=None),
                       scene, set(range(10)), {7}, {'f'}, 'new_teach')
    assert row['evidence_kind'] == 'explicit_teaching' and row['teaching_id'] == 7
    d_new = fresh.describe()[0]
    assert d_new['evidence_status'] == 'teaching_only' and d_new['protocol_status'] == 'unverified_draft'
    assert d_new['evidence_counts']['explicit_teaching'] == 1 and d_new['evidence_counts']['unverified_observation'] == 0
    assert d_new['last'][0]['teaching'] is True and d_new['last'][0]['teaching_id'] == 7

    rej, = fresh.apply(_finding(prior=1, teaching=None, source='statement', before=0, after=9, feedback='unclear', visual=None),
                       scene, set(range(10)), set(), {'f'}, 'no_teach_stmt')
    assert rej['status'] == 'rejected' and rej['reason'] == 'no_isolated_input' and len(fresh.rules[0].evidence) == 1

    fresh.apply(_finding(prior=1, source='player', feedback='support'),
                replace(scene, player_actions=_player_demo()), set(range(10)), set(), {'f'}, 'new_demo')
    fresh.apply(_finding(prior=1, source='actor', feedback='support', visual=None),
                replace(scene, inputs=(Edge(250, 1, 'f', True, 0, 0), Edge(345, 1, 'f', False, 0, 0))),
                set(range(10)), set(), {'f'}, 'new_actor')
    assert fresh.describe()[0]['verified'] is True and fresh.describe()[0]['protocol_status'] == 'verified'
