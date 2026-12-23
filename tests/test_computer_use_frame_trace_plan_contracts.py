"""Offline async JSONL regressions for frame-trace plan fields (beats, used_fallback, guard_controls)."""
from __future__ import annotations

import json
import threading
from types import SimpleNamespace as NS

import numpy as np
import pytest

from src.computer_use.fast_actor.learning.frame_trace import EpisodeFrameTraceRecorder
from src.computer_use.fast_actor.learning.frame_trace_format import (
    SampleTraceItem,
    is_combat_priority,
    sample_item_fields,
)
from src.computer_use.fast_actor.learning.frame_trace_trials import (
    GUARD_CONTROLS_SOURCE_CONTROL_ONLY,
    INVALID_BEATS_CODE,
    snapshot_trial_pointers,
)
from src.computer_use.fast_actor.learning.recording_types import Sample, SceneState
from src.computer_use.realtime.horizon_contracts import trial_primary_controls, trial_primary_yield_counts
from src.computer_use.realtime.trajectory import Motion


def _bounded_close(recorder: EpisodeFrameTraceRecorder, *, limit_sec: float = 2.0):
    box: dict[str, object] = {}

    def run():
        try:
            box['value'] = recorder.close(reason='test')
        except BaseException as exc:  # pragma: no cover - surfaced below
            box['error'] = exc

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(timeout=limit_sec)
    assert not thread.is_alive(), f'recorder.close() exceeded {limit_sec}s'
    if 'error' in box:
        raise box['error']  # type: ignore[misc]
    return box['value']


def _roundtrip(tmp_path, case_map: dict[str, dict]) -> tuple[dict[str, dict], dict[str, dict]]:
    rec = EpisodeFrameTraceRecorder(tmp_path, label='plans', queue_size=128)
    events: dict[str, dict] = {}
    try:
        for frame, (name, fields) in enumerate(case_map.items(), 1):
            ev = {'frame': frame, 'reason': 'timed_guard', 'control': 'j', 'state': 'finished', **fields}
            events[name] = ev
            snap = snapshot_trial_pointers(NS(trial=None, guard=None, appointment=None, pending=None, history=[ev]), frame)
            scene = SceneState(Sample(frame, frame * 10, 1, b'', None, None, Motion(), 0), {}, (), None)
            assert rec.enqueue_sample(scene, trials=snap)
    finally:
        meta = _bounded_close(rec)
    assert meta['status'] == 'closed'
    assert not any(meta['counts'][k] for k in ('write_errors', 'dropped_samples', 'dropped_edges'))
    assert rec.dir is not None
    rows = [json.loads(line) for line in (rec.dir / 'frames.jsonl').read_bytes().splitlines()]
    return events, {name: row['trials']['latest_trial'] for (name, _), row in zip(case_map.items(), rows, strict=True)}


def test_async_jsonl_plan_fields_match_canonical_reader_across_beats_fallback_and_duplicates(tmp_path):
    first = {'beat': 0, 'control': 'j', 'reason': 'occupied'}
    second_e = {'beat': 1, 'control': 'e', 'reason': 'player_overlap'}
    second_j = {'beat': 1, 'control': 'j', 'reason': 'occupied'}
    two = {'guard_controls': ['j', 'e'], 'primary_yielded': [first, second_e]}
    raw_j = {'yielded': {'j': 'occupied'}}
    raw_e = {'yielded': {'e': 'occupied'}, 'guard_controls': ['j', 'e']}
    big_blob = {'payload': 'X' * 4096}

    cases: dict[str, dict] = {
        # Leader extra counterexample: truthy non-bool used_fallback + same-key beat 1 must isolate guard_controls.
        'truthy_flag_same_key_beat1': {
            'guard_controls': ['j'], 'beats': '2', 'used_fallback': 'no', 'primary_yielded': [first, second_j],
        },
        # Combined bad fields matching existing test shape (beat 0 only -> single first-key guard_controls stays top-level).
        'combined_bad_beat0_only': {
            'guard_controls': [big_blob, 'j'], 'beats': '2', 'used_fallback': 'no', 'primary_yielded': [first],
        },
        # Truthy non-bool used_fallback with extra key 'e'.
        'raw_truthy_num': {**raw_e, 'beats': 2, 'used_fallback': 1},
        'explicit_truthy_text': {**two, 'beats': 2, 'used_fallback': 'no'},
        'truthy_no_plan_fields': {**raw_j, 'used_fallback': 'yes'},
        # Explicit falsy non-bool used_fallback preserves top-level plan logic.
        'falsy_zero': {**raw_e, 'beats': 2, 'used_fallback': 0},
        'falsy_empty_str': {**two, 'beats': 2, 'used_fallback': ''},
        'falsy_none': {**two, 'beats': 2, 'used_fallback': None},
        # Real boolean used_fallback takes priority cleanly (even with bad original beats).
        'true_fallback': {**two, 'beats': 2, 'used_fallback': True},
        'true_fallback_bad_beats': {**two, 'beats': '2', 'used_fallback': True},
        'false_fallback': {**two, 'beats': 2, 'used_fallback': False},
        # Beats states without fallback: missing, None, 0, valid, and all invalid forms.
        'beats_missing': raw_j,
        'beats_none': {**raw_j, 'beats': None},
        'beats_zero': {**raw_j, 'beats': 0},
        'beats_valid': {**two, 'beats': 2},
        'beats_neg': {**raw_j, 'beats': -1},
        'beats_bool': {**two, 'beats': True},
        'beats_str': {**raw_j, 'beats': '2'},
        'beats_float': {**two, 'beats': 1.5},
        'beats_numpy': {**two, 'beats': np.int64(2)},
        'beats_obj': {**raw_j, 'beats': big_blob},
        # Duplicate guard_controls deduplicated before 8-item cap.
        'dup_contradiction': {**raw_e, 'beats': 2, 'guard_controls': list('jejejejek')},
        'dup_valid_raw': {**raw_e, 'beats': 2, 'guard_controls': list('jjjjjjjje')},
        'dup_valid_explicit': {**two, 'beats': 2, 'guard_controls': list('jjjjjjjje')},
        'dup_order_preserved': {**raw_e, 'beats': 2, 'guard_controls': ['j', 'e', 'e', 'j']},
        'set_deterministic': {**raw_e, 'beats': 2, 'guard_controls': {'e', 'j'}},
    }

    events, logged = _roundtrip(tmp_path, cases)

    # Every single case preserves canonical trial_primary_yield_counts identically across JSONL round-trip!
    for name, ev in events.items():
        assert trial_primary_yield_counts(logged[name]) == trial_primary_yield_counts(ev), name
        raw_text = json.dumps(logged[name], allow_nan=False)
        assert 'XXXX' not in raw_text, name

    # Extra counterexample assertions: both rows kept, readback counts 1 (not 2), guard_controls isolated.
    ex = logged['truthy_flag_same_key_beat1']
    assert 'used_fallback' not in ex and ex['used_fallback_invalid'] == 'truthy'
    assert 'beats' not in ex and 'guard_controls' not in ex
    assert ex['declared_plan'] == {'beats': INVALID_BEATS_CODE, 'guard_controls': ['j']}
    assert ex['primary_yielded'] == [first, second_j]
    assert trial_primary_yield_counts(ex) == {'occupied': 1}

    # Combined bad fields with beat 0 only: first-key guard_controls stays top-level, beats in declared_plan.
    cb = logged['combined_bad_beat0_only']
    assert cb['guard_controls'] == ['j'] and 'beats' not in cb and 'used_fallback' not in cb
    assert cb['used_fallback_invalid'] == 'truthy' and cb['declared_plan'] == {'beats': INVALID_BEATS_CODE}

    # Truthy non-bool with no plan fields omits empty declared_plan.
    assert 'declared_plan' not in logged['truthy_no_plan_fields']
    assert logged['truthy_no_plan_fields']['used_fallback_invalid'] == 'truthy'

    # Explicit falsy non-bool preserves top-level plan and records used_fallback_invalid='falsy'.
    for k in ('falsy_zero', 'falsy_empty_str', 'falsy_none'):
        assert 'used_fallback' not in logged[k] and logged[k]['used_fallback_invalid'] == 'falsy'
        assert logged[k]['beats'] == 2 and logged[k]['guard_controls'] == ['j', 'e']
        assert 'declared_plan' not in logged[k]

    # Real boolean used_fallback.
    for k in ('true_fallback', 'true_fallback_bad_beats'):
        assert logged[k]['used_fallback'] is True
        assert all(f not in logged[k] for f in ('beats', 'guard_controls', 'used_fallback_invalid', 'declared_plan'))
    assert logged['false_fallback']['used_fallback'] is False and 'used_fallback_invalid' not in logged['false_fallback']

    # Beats semantics: missing vs None vs 0 vs valid vs INVALID_BEATS_CODE.
    assert 'beats' not in logged['beats_missing']
    assert 'beats' in logged['beats_none'] and logged['beats_none']['beats'] is None
    assert logged['beats_zero']['beats'] == 0 and logged['beats_valid']['beats'] == 2
    for k in ('beats_neg', 'beats_bool', 'beats_str', 'beats_float', 'beats_numpy', 'beats_obj'):
        assert logged[k]['beats'] == INVALID_BEATS_CODE, k

    # Deduplication before cap & ordering.
    assert logged['dup_contradiction']['guard_controls'] == ['j', 'e', 'k']
    assert logged['dup_valid_raw']['guard_controls'] == ['j', 'e']
    assert logged['dup_valid_explicit']['guard_controls'] == ['j', 'e']
    assert logged['dup_order_preserved']['guard_controls'] == ['j', 'e']
    assert logged['set_deterministic']['guard_controls'] == ['e', 'j']


def test_same_frame_collisions_eliminated_and_declared_plan_is_deeply_frozen():
    first = {'beat': 0, 'control': 'j', 'reason': 'occupied'}
    second = {'beat': 1, 'control': 'e', 'reason': 'player_overlap'}
    two = {'guard_controls': ['j', 'e'], 'primary_yielded': [first, second]}
    raw_j = {'yielded': {'j': 'occupied'}}
    raw_e = {'yielded': {'e': 'occupied'}, 'guard_controls': ['j', 'e']}

    def snap_same_frame(fields: dict) -> dict:
        ev = {'frame': 25, 'reason': 'timed_guard', 'state': 'finished', 'control': 'j', **fields}
        return snapshot_trial_pointers(NS(trial=None, guard=None, appointment=None, pending=None, history=[ev]), 25)['latest_trial']

    pairs = [
        ({**raw_j, 'beats': '2'}, raw_j),
        ({**two, 'beats': '2'}, two),
        ({**raw_e, 'beats': 2, 'used_fallback': 1}, {**raw_e, 'beats': 2, 'used_fallback': 0}),
        ({**two, 'beats': 2, 'used_fallback': 'no'}, {**two, 'beats': 2}),
        ({**raw_e, 'beats': 2, 'guard_controls': list('jjjjjjjje')}, {**raw_e, 'beats': 2, 'guard_controls': list('jjjjjjjj')}),
        ({**raw_e, 'beats': 2, 'guard_controls': list('jejejejek')}, {**raw_e, 'beats': 2, 'guard_controls': list('jejejeje')}),
        ({**two, 'beats': 2, 'guard_controls': list('jjjjjjjje')}, {**two, 'beats': 2, 'guard_controls': list('jjjjjjjj')}),
    ]
    for left, right in pairs:
        assert snap_same_frame(left) != snap_same_frame(right)

    # Deep freeze of declared_plan & isolation from source mutations + unchanged priority.
    src_controls = ['j', 'e']
    src_py = [dict(first), dict(second)]
    ev = {
        'frame': 9, 'reason': 'timed_guard', 'state': 'finished', 'control': 'j',
        'beats': '2', 'used_fallback': 'no', 'guard_controls': src_controls, 'primary_yielded': src_py,
    }
    snap = snapshot_trial_pointers(NS(trial=None, guard=None, appointment=None, pending=None, history=[ev]), 12)
    item = SampleTraceItem(dropped_before=0, **sample_item_fields(SceneState(Sample(12, 120, 1, b'', 0.8, None, Motion(), 0), {}, (), None), trials=snap))

    src_controls.append('k')
    src_py[0]['reason'] = 'tampered'
    assert is_combat_priority(item) is False  # finished routine frame is not promoted!
    assert item.trials is not None
    dp = item.trials['latest_trial']['declared_plan']
    assert dp['beats'] == INVALID_BEATS_CODE and dp['guard_controls'] == ('j', 'e')
    with pytest.raises(TypeError):
        dp['beats'] = 1  # type: ignore[index]
    with pytest.raises(TypeError):
        dp['guard_controls'] = ()  # type: ignore[index]


def test_async_jsonl_nonempty_unusable_guard_controls_preserves_later_beats_and_distinctions(tmp_path):
    j0 = {'beat': 0, 'control': 'j', 'reason': 'occupied'}
    j1 = {'beat': 1, 'control': 'j', 'reason': 'player_overlap'}
    rows = [j0, j1]
    base = {'yielded': {'j': 'occupied'}, 'primary_yielded': rows}
    private_blob = {'secret': 'PRIVATE-' * 256}

    unusable_variants = {
        'blank': [''],
        'null': [None],
        'mixed': [False, 1, private_blob, ''],
        'tuple': (None,),
        'set': {''},
        'frozenset': frozenset({1}),
        'str_scalar': 'j',
        'dict_mapping': private_blob,
        'bool_true': True,
        'int_nonzero': 1,
        'float_nonzero': 1.5,
    }
    cases: dict[str, dict] = {}
    for label, raw_controls in unusable_variants.items():
        cases[f'{label}_omitted'] = {**base, 'guard_controls': raw_controls}
        cases[f'{label}_null_beats'] = {**base, 'guard_controls': raw_controls, 'beats': None}
    cases.update({
        'missing': base,
        'missing_null_beats': {**base, 'beats': None},
        'empty_list': {**base, 'guard_controls': []},
        'none_controls': {**base, 'guard_controls': None},
        'zero_scalar': {**base, 'guard_controls': 0},
        'false_scalar': {**base, 'guard_controls': False},
        'empty_str': {**base, 'guard_controls': ''},
        'valid_j': {**base, 'guard_controls': ['j']},
        'mixed_valid_j': {**base, 'guard_controls': [private_blob, 'j']},
        'fallback_true': {**base, 'guard_controls': [None], 'used_fallback': True},
        'fallback_truthy': {**base, 'guard_controls': [None], 'used_fallback': 'no'},
        'fallback_false': {**base, 'guard_controls': [None], 'used_fallback': False},
        'fallback_falsy': {**base, 'guard_controls': [None], 'used_fallback': 0},
        'beats_one': {**base, 'guard_controls': [None], 'beats': 1},
        'beats_two': {**base, 'guard_controls': [None], 'beats': 2},
        'beats_invalid': {**base, 'guard_controls': [None], 'beats': '2'},
        'empty_primary': {'yielded': {'j': 'occupied'}, 'guard_controls': [None], 'primary_yielded': []},
        'beat0_only': {'yielded': {'j': 'occupied'}, 'guard_controls': [None], 'primary_yielded': [j0]},
        'legacy_no_py': {'yielded': {'j': 'occupied'}, 'guard_controls': [None]},
        'no_control': {**base, 'guard_controls': [None], 'control': None},
        'blank_control': {**base, 'guard_controls': [None], 'control': ''},
    })

    events, logged = _roundtrip(tmp_path, cases)

    for name, ev in events.items():
        assert trial_primary_controls(logged[name]) == trial_primary_controls(ev), name
        assert trial_primary_yield_counts(logged[name]) == trial_primary_yield_counts(ev), name
        assert logged[name]['yielded'] == ev['yielded'], name
        assert logged[name].get('primary_yielded') == ev.get('primary_yielded'), name
        assert 'PRIVATE-' not in json.dumps(logged[name], allow_nan=False), name

    triggered = (
        [f'{label}_omitted' for label in unusable_variants]
        + [f'{label}_null_beats' for label in unusable_variants]
        + ['fallback_false', 'fallback_falsy']
    )
    for name in triggered:
        assert logged[name]['guard_controls'] == ['j'], name
        assert logged[name]['guard_controls_source'] == GUARD_CONTROLS_SOURCE_CONTROL_ONLY, name
        assert trial_primary_yield_counts(logged[name]) == {'occupied': 1, 'player_overlap': 1}, name

    # Valid ['j'] and mixed [private, 'j'] remain distinct from broken [None], and both distinct from missing/empty.
    for name in ('valid_j', 'mixed_valid_j'):
        assert logged[name]['guard_controls'] == ['j']
        assert 'guard_controls_source' not in logged[name]
    assert {k: v for k, v in logged['valid_j'].items() if k != 'frame'} != {
        k: v for k, v in logged['null_omitted'].items() if k != 'frame'
    }
    assert {k: v for k, v in logged['missing'].items() if k != 'frame'} != {
        k: v for k, v in logged['null_omitted'].items() if k != 'frame'
    }
    assert {k: v for k, v in logged['missing_null_beats'].items() if k != 'frame'} != {
        k: v for k, v in logged['null_null_beats'].items() if k != 'frame'
    }

    untouched = (
        'missing', 'missing_null_beats', 'empty_list', 'none_controls', 'zero_scalar', 'false_scalar', 'empty_str',
        'fallback_true', 'fallback_truthy', 'beats_one', 'beats_two', 'beats_invalid',
        'empty_primary', 'beat0_only', 'legacy_no_py', 'no_control', 'blank_control',
    )
    for name in untouched:
        assert 'guard_controls' not in logged[name] and 'guard_controls_source' not in logged[name], name


def test_control_only_avoids_arbitrary_bool_skips_opportunity_and_freezes_queue_snapshot():
    class ExplodingBool:
        def __bool__(self) -> bool:
            raise AssertionError('__bool__ must not be called on unknown guard_controls object')

    j0 = {'beat': 0, 'control': 'j', 'reason': 'occupied'}
    j1 = {'beat': 1, 'control': 'j', 'reason': 'player_overlap'}

    # Arbitrary object must never trigger __bool__ and opportunity must remain untouched.
    short_unknown = NS(
        trial=None, guard=None, appointment=None, pending=None,
        guard_journal=NS(
            opportunities=[{'frame': 5, 'move': 1, 'policy': 1, 'status': 'scheduled', 'control': 'j',
                            'guard_controls': [None]}],
            recent_retirements=[],
        ),
        history=[{
            'frame': 5, 'reason': 'timed_guard', 'state': 'finished', 'control': 'j',
            'guard_controls': ExplodingBool(), 'yielded': {'j': 'occupied'}, 'primary_yielded': [j0, j1],
        }],
    )
    snap_unknown = snapshot_trial_pointers(short_unknown, 5)
    assert snap_unknown is not None
    assert 'guard_controls' not in snap_unknown['opportunity']
    assert 'guard_controls_source' not in snap_unknown['opportunity']
    assert 'guard_controls' not in snap_unknown['latest_trial']
    assert 'guard_controls_source' not in snap_unknown['latest_trial']

    # Deep freeze and mutation isolation on queued SampleTraceItem without promoting priority.
    src_controls: list[object] = [None]
    src_py = [dict(j0), dict(j1)]
    ev = {
        'frame': 9, 'reason': 'timed_guard', 'state': 'finished', 'control': 'j',
        'guard_controls': src_controls, 'yielded': {'j': 'occupied'}, 'primary_yielded': src_py,
    }
    snap = snapshot_trial_pointers(NS(trial=None, guard=None, appointment=None, pending=None, history=[ev]), 12)
    item = SampleTraceItem(
        dropped_before=0,
        **sample_item_fields(SceneState(Sample(12, 120, 1, b'', 0.8, None, Motion(), 0), {}, (), None), trials=snap),
    )
    src_controls.append('e')
    src_py[1]['reason'] = 'tampered'
    assert is_combat_priority(item) is False
    assert item.trials is not None
    lt = item.trials['latest_trial']
    assert lt['guard_controls'] == ('j',)
    assert lt['guard_controls_source'] == GUARD_CONTROLS_SOURCE_CONTROL_ONLY
    assert lt['primary_yielded'][1]['reason'] == 'player_overlap'
    with pytest.raises(TypeError):
        lt['guard_controls_source'] = 'mutated'  # type: ignore[index]


def test_control_only_skips_non_native_subclasses_without_invoking_callbacks():
    called: list[str] = []
    def fail(tag: str):
        called.append(tag)
        raise AssertionError(tag)
    class Opaque:
        def __bool__(self) -> bool:
            return fail('opaque.__bool__')
    class BadNum:
        def __ne__(self, other: object) -> object:
            called.append(f'{type(self).__name__}.__ne__')
            return Opaque()
    class BadInt(BadNum, int): ...
    class BadFloat(BadNum, float): ...
    class BadLen:
        def __len__(self) -> int:
            return fail(f'{type(self).__name__}.__len__')
    class BadDict(BadLen, dict): ...
    class BadStr(BadLen, str):
        def __bool__(self) -> bool:
            return fail('str.__bool__')
    class BadMeta(type):
        mode = 'compare'
        def __hash__(cls) -> int:
            return fail('meta.__hash__')
        def __eq__(cls, other: object) -> object:
            called.append('meta.__eq__')
            if cls.mode == 'compare':
                raise AssertionError('meta.__eq__')
            return Opaque() if cls.mode == 'truth' else True
    class Foreign(metaclass=BadMeta):
        def __len__(self) -> int:
            called.append('foreign.__len__')
            return 1
    rows = [{'beat': 0, 'control': 'j', 'reason': 'occupied'}, {'beat': 1, 'control': 'j', 'reason': 'player_overlap'}]
    def snap(raw: object, ctrl: object = 'j') -> tuple[dict, dict]:
        ev = {'frame': 1, 'reason': 'timed_guard', 'state': 'finished', 'control': ctrl,
              'guard_controls': raw, 'yielded': {'j': 'occupied'}, 'primary_yielded': rows}
        return ev, snapshot_trial_pointers(NS(trial=None, guard=None, appointment=None, pending=None, history=[ev]), 1)['latest_trial']
    for raw, ctrl in (
        (BadInt(1), 'j'), (BadFloat(1.0), 'j'), (BadDict(k=1), 'j'), (BadStr('x'), 'j'), ([None], BadStr('j')),
        *((BadMeta(f'Foreign_{m}', (Foreign,), {'mode': m})(), 'j') for m in ('compare', 'truth', 'spoof')),
    ):
        _, lt = snap(raw, ctrl)
        assert not called and lt['primary_yielded'] == rows and lt['yielded'] == {'j': 'occupied'}
        assert 'guard_controls' not in lt and 'guard_controls_source' not in lt
    for sample, wanted in ((-2, True), (0.5, True), (True, True), (-0.0, False), (0, False), (False, False), (None, False)):
        ev, lt = snap(sample)
        assert ('guard_controls_source' in lt) is wanted and trial_primary_yield_counts(lt) == trial_primary_yield_counts(ev)
