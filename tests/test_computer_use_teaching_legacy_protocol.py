"""Offline positive, negative, and roundtrip tests for legacy merged teaching protocol trustworthiness."""
from dataclasses import replace
import json
from threading import Event

import pytest

from src.computer_use.fast_actor.learning.archive import Archive, Journal
from src.computer_use.fast_actor.learning.library import describe as describe_archive
from src.computer_use.fast_actor.learning.recording import Edge
from src.computer_use.fast_actor.learning.strategy import Strategy
from src.computer_use.fast_actor.learning.teaching import Curriculum, Observation
from src.computer_use.fast_actor.learning.tutor import Tutor
from src.computer_use.realtime.learned_state import StateCue, StateMonitor
from src.computer_use.realtime.visual_pattern import Rectangle
from tests.test_computer_use_teaching_isolation import _finding, _player_demo, _scene


def _roundtrip(tmp_path, name: str, book: Curriculum) -> Curriculum:
    path = tmp_path / f'{name}.json'
    arch = Archive(path, 'offline')
    st = Strategy()
    st.curriculum = book
    arch.save(st)
    raw = arch.path.read_bytes()
    reopened = Strategy()
    Archive(path, 'offline').restore(reopened)
    restored = reopened.curriculum
    assert restored == book == Journal.model_validate_json(raw).curriculum
    assert describe_archive(arch.path, 'learning')['mechanics'] == book.describe(include_all=True)
    assert arch.path.read_bytes() == raw
    return restored


def _inspect(book: Curriculum, active_bgr):
    entry, = book.describe()
    monitor = StateMonitor()
    monitor.install(book.rules)
    monitor.observe(active_bgr, 1, 1)
    unavailable = sorted(monitor.observe(active_bgr, 2, 1))
    prompt = Tutor(None, None, Event(), 'offline', book).prompt(1)
    assert json.loads(prompt[prompt.index('[{'):]) == [entry]
    return entry, dict(monitor.entries), unavailable


@pytest.mark.parametrize('intent', ['prefer', 'avoid'])
@pytest.mark.parametrize(
    'proof_fields,expected_tid',
    [
        (dict(teaching=True), None),
        (dict(teaching=True, teaching_id=7), 7),
    ],
)
def test_intermediate_merged_teaching_press_never_promotes_legacy_protocol(tmp_path, intent, proof_fields, expected_tid):
    scene = _scene()
    shown = set(range(10))
    controls = {'f', 'move_relative'}
    active_bgr = scene.samples[2].decode()
    cue = StateCue.learn(Rectangle(left=100, right=500, top=100, bottom=500), active_bgr, scene.samples[6].decode())

    raw_legacy = {
        'pending_teachings': [],
        'rules': [dict(
            number=1,
            hypothesis='Bright panel indicates a response window',
            experiment='Repeat the press while panning the camera',
            criterion='Confirmation appears while the camera moves',
            intent=intent,
            control='f',
            cue=cue.model_dump(),
            sources=['teaching', 'player'],
            evidence=[dict(
                clip='legacy_merged_clip',
                source='player',
                before=2,
                after=6,
                actual_press_ms=280,
                feedback='support',
                evidence='The same panel changes after input',
                state_matched=True,
                **proof_fields,
            )],
        )],
    }

    book = Curriculum.model_validate_json(json.dumps(raw_legacy))
    initial_json = book.model_dump_json()
    book = _roundtrip(tmp_path, f'init_{intent}_{expected_tid}', book)
    assert book.model_dump_json() == initial_json

    first = book.rules[0].evidence[0]
    assert first.has_teaching_proof is True
    assert first.has_verified_input is False
    assert first.has_unverified_press is True
    assert first.has_unverified_protocol_basis is True
    assert first.evidence_kind == 'explicit_teaching'
    assert first.teaching is True and first.teaching_id == expected_tid
    assert first.actual_press_ms == 280 and first.actual_release_ms is None and first.input_verified is False
    assert first.feedback == 'support' and first.source == 'player' and book.rules[0].cue is not None

    entry0, entries0, unavail0 = _inspect(book, active_bgr)
    assert not entry0['verified'] and entry0['evidence_status'] == 'teaching_only'
    assert entry0['protocol_status'] == 'legacy_unverified'
    assert entry0['latest_isolated'] is None
    assert entry0['evidence_counts'] == dict(
        explicit_teaching=1, isolated_input=0, matched_support=0, isolated_contradict=0, unverified_observation=0,
    )
    assert entries0 == {} and unavail0 == []

    tap_clip = replace(scene, inputs=(Edge(250, 1, 'f', True, 0, 0), Edge(345, 1, 'f', False, 0, 0)))
    orig_exp, orig_crit, orig_cue = book.rules[0].experiment, book.rules[0].criterion, book.rules[0].cue

    stages = [
        ('new_1', 'support', False, 'isolated_unverified', 1, 1, 0),
        ('new_2', 'support', True, 'verified', 2, 2, 0),
        ('new_3', 'contradict', False, 'contradicted', 3, 2, 1),
        ('new_4', 'support', False, 'isolated_unverified', 4, 3, 1),
        ('new_5', 'support', True, 'verified', 5, 4, 1),
    ]
    for digest, fb, expected_verified, expected_ev_status, iso_cnt, sup_cnt, con_cnt in stages:
        row, = book.apply(
            _finding(
                prior=1, intent=intent, source='actor', feedback=fb, visual=None,
                experiment='Press without any camera motion',
                criterion='Confirmation with a fixed camera',
            ),
            tap_clip, shown, set(), controls, digest,
        )
        assert row['feedback'] == fb
        book = _roundtrip(tmp_path, f'{intent}_{expected_tid}_{digest}', book)
        rule = book.rules[0]
        assert (rule.experiment, rule.criterion, rule.cue) == (orig_exp, orig_crit, orig_cue)
        assert rule.evidence[0] == first

        entry, entries, unavail = _inspect(book, active_bgr)
        assert entry['verified'] is expected_verified
        assert entry['evidence_status'] == expected_ev_status
        assert entry['protocol_status'] == 'legacy_unverified'
        assert entry['latest_isolated']['actual_release_ms'] == 345
        assert entry['evidence_counts'] == dict(
            explicit_teaching=1, isolated_input=iso_cnt, matched_support=sup_cnt,
            isolated_contradict=con_cnt, unverified_observation=0,
        )
        assert entries == ({1: 'f'} if expected_verified and intent == 'prefer' else {})
        assert unavail == (['f'] if expected_verified and intent == 'avoid' else [])

        before_dup = book.model_dump_json()
        dup, = book.apply(
            _finding(prior=1, intent=intent, source='actor', feedback=fb, visual=None),
            tap_clip, shown, set(), controls, digest,
        )
        assert dup['reason'] == 'duplicate' and book.model_dump_json() == before_dup


@pytest.mark.parametrize('intent', ['prefer', 'avoid'])
def test_pure_new_merged_teaching_and_clean_verification_still_promote_protocol(tmp_path, intent):
    scene = _scene()
    shown = set(range(10))
    controls = {'f', 'move_relative'}
    active_bgr = scene.samples[2].decode()
    demo_clip = replace(scene, player_actions=_player_demo())
    tap_clip = replace(scene, inputs=(Edge(250, 1, 'f', True, 0, 0), Edge(345, 1, 'f', False, 0, 0)))

    # 1. Pure new merged teaching + clean isolated player demo -> 1 clean Actor support verifies both rule & protocol.
    merged = Curriculum()
    r_demo, = merged.apply(
        _finding(teaching=7, intent=intent, source='player', feedback='support'),
        demo_clip, shown, {7}, controls, 'fresh_merged_demo',
    )
    assert r_demo['status'] == 'hypothesis' and merged.rules[0].evidence[0].teaching_id == 7
    assert merged.rules[0].evidence[0].actual_release_ms == 360 and merged.rules[0].evidence[0].input_verified is True
    assert not merged.rules[0].evidence[0].has_unverified_protocol_basis
    merged = _roundtrip(tmp_path, f'fresh_merged_{intent}_1', merged)
    assert merged.describe()[0]['protocol_status'] == 'unverified_draft'

    merged.apply(
        _finding(prior=1, intent=intent, source='actor', feedback='support', visual=None),
        tap_clip, shown, set(), controls, 'fresh_merged_actor',
    )
    merged = _roundtrip(tmp_path, f'fresh_merged_{intent}_2', merged)
    entry, entries, unavail = _inspect(merged, active_bgr)
    assert entry['verified'] is True and entry['protocol_status'] == 'verified'
    assert entries == ({1: 'f'} if intent == 'prefer' else {})
    assert unavail == (['f'] if intent == 'avoid' else [])

    # 2. Pure new explicit statements (0 and -1) + clean demo + clean Actor support verify both rule & protocol.
    stmt_book = Curriculum()
    stmt_book.apply(
        _finding(teaching=0, reported_claim='bright panel', intent=intent, source='statement',
                 before=0, after=9, feedback='unclear', visual=None),
        scene, shown, {0}, controls, 'fresh_stmt_0', brief='Player says bright panel responds to f',
    )
    stmt_book.apply(
        _finding(prior=1, teaching=-1, intent=intent, source='statement',
                 before=0, after=9, feedback='unclear', visual=None),
        scene, shown, {-1}, controls, 'fresh_stmt_neg1',
    )
    stmt_book.apply(
        _finding(prior=1, intent=intent, source='player', feedback='support'),
        demo_clip, shown, set(), controls, 'fresh_stmt_demo',
    )
    stmt_book.apply(
        _finding(prior=1, intent=intent, source='actor', feedback='support', visual=None),
        tap_clip, shown, set(), controls, 'fresh_stmt_actor',
    )
    stmt_book = _roundtrip(tmp_path, f'fresh_stmt_{intent}', stmt_book)
    s_entry, s_entries, s_unavail = _inspect(stmt_book, active_bgr)
    assert s_entry['verified'] is True and s_entry['protocol_status'] == 'verified'
    assert stmt_book.rules[0].evidence[0].teaching_id == 0 and stmt_book.rules[0].evidence[1].teaching_id == -1
    assert s_entries == ({1: 'f'} if intent == 'prefer' else {})
    assert s_unavail == (['f'] if intent == 'avoid' else [])

    # 3. Pure new teaching + confounded player press rejects press (no unverified press stored), not legacy_unverified.
    pan_demo = replace(demo_clip, inputs=(Edge(290, 1, 'move_relative', False, 90, 0),))
    pan_book = Curriculum()
    r_pan, = pan_book.apply(
        _finding(teaching=7, intent=intent, source='player', feedback='support'),
        pan_demo, shown, {7}, controls, 'fresh_pan_teach',
    )
    assert r_pan['actual_press_ms'] is None and 'actor_pointer_motion' in r_pan['input_issues']
    assert pan_book.rules[0].cue is None and pan_book.describe()[0]['protocol_status'] == 'unverified_draft'
    pan_book.apply(_finding(prior=1, intent=intent, source='player', feedback='support'),
                   demo_clip, shown, set(), controls, 'fresh_pan_clean_demo')
    pan_book.apply(_finding(prior=1, intent=intent, source='actor', feedback='support', visual=None),
                   tap_clip, shown, set(), controls, 'fresh_pan_clean_actor')
    pan_book = _roundtrip(tmp_path, f'fresh_pan_{intent}', pan_book)
    assert pan_book.describe()[0]['verified'] is True and pan_book.describe()[0]['protocol_status'] == 'verified'


def test_unverified_press_with_unclear_or_unverified_support_without_press_still_marks_legacy():
    # Legacy merged teaching row with actual_press_ms but unclear feedback still taints protocol_status.
    unclear_press = Observation(
        clip='c1', source='player', before=2, after=6, actual_press_ms=280,
        feedback='unclear', evidence='e', state_matched=False, teaching=True, teaching_id=7,
        actual_release_ms=None, input_verified=False,
    )
    assert unclear_press.evidence_kind == 'explicit_teaching'
    assert unclear_press.has_unverified_press is True and unclear_press.has_unverified_protocol_basis is True

    # Tampered/legacy teaching row claiming support without verified input still taints protocol_status.
    support_no_press = Observation(
        clip='c2', source='player', before=2, after=6, actual_press_ms=None,
        feedback='support', evidence='e', state_matched=True, teaching=True, teaching_id=7,
        actual_release_ms=None, input_verified=False,
    )
    assert support_no_press.evidence_kind == 'explicit_teaching'
    assert support_no_press.has_unverified_press is False and support_no_press.has_unverified_protocol_basis is True
