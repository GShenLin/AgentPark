"""Regression tests for strict cross-round limitation identity, selection, and legacy archives."""
from __future__ import annotations

from copy import deepcopy
from threading import Event

from src.computer_use.fast_actor.learning.archive import Archive, Journal, write_record
from src.computer_use.fast_actor.learning.contracts import Prerequisite, dedupe_prerequisites
from src.computer_use.fast_actor.learning.navigation import Navigator
from src.computer_use.fast_actor.learning.strategy import Strategy


def test_remember_limits_dedupes_same_place_and_limitation_updates_order_and_keeps_paraphrase():
    strategy = Strategy()
    progress = {
        'history': [
            {
                'place': '血迹宽石阶前石坪（红鼓与红灯笼绳旁）',
                'limitation': '角色正前的乱石矮墙挡住前进路线，未见越墙或登阶。',
                'evidence': 'ev-wall',
            },
            {
                'place': '陶罐架旁石坪（堕落将军：武轩战场）',
                'limitation': '此处无法使用召唤类影之武装',
                'evidence': 'ev-44',
            },
            {
                'place': '陶罐架旁石坪（堕落将军：武轩战场）',
                'limitation': '此处无法使用召唤类影之武装',
                'evidence': 'ev-45',
            },
            {
                'place': '陶罐架旁石坪（堕落将军：武轩战场）',
                'limitation': '画面下方仍显示“此处无法使用召唤类影之武装”。',
                'evidence': 'ev-46',
            },
            {
                'place': '陶罐架旁石坪（堕落将军：武轩战场）',
                'limitation': '此处无法使用召唤类影之武装',
                'evidence': 'ev-47',
            },
        ]
    }
    original_progress = deepcopy(progress)

    strategy.remember_limits(progress)

    assert progress == original_progress
    assert len(strategy.prerequisites) == 3

    recent = strategy.context([])['previous_requirements']
    assert recent == [
        {
            'place': '血迹宽石阶前石坪（红鼓与红灯笼绳旁）',
            'limitation': '角色正前的乱石矮墙挡住前进路线，未见越墙或登阶。',
            'evidence': 'ev-wall',
        },
        {
            'place': '陶罐架旁石坪（堕落将军：武轩战场）',
            'limitation': '画面下方仍显示“此处无法使用召唤类影之武装”。',
            'evidence': 'ev-46',
        },
        {
            'place': '陶罐架旁石坪（堕落将军：武轩战场）',
            'limitation': '此处无法使用召唤类影之武装',
            'evidence': 'ev-47',
        },
    ]
    prompt = strategy.visual_prompt([])
    assert '角色正前的乱石矮墙挡住前进路线' in prompt
    assert 'ev-47' in prompt
    assert 'ev-44' not in prompt
    assert 'ev-45' not in prompt


def test_strict_identity_preserves_case_identifiers_internal_text_and_punctuation():
    distinct_pairs = [
        ('gate', 'Code AbC required', 'gate', 'Code abc required'),
        ('gate', 'Maße prüfen', 'gate', 'Masse prüfen'),
        ('A1', 'access denied', 'a1', 'access denied'),
        ('gate', 'Cannot open .', 'gate', 'Cannot open ..'),
        ('gate', 'cannot enter', 'gate', 'cannot enter.'),
        ('gate', 'cannot enter', 'gate', 'cannot enter?'),
        ('gate', 'cannot enter', 'gate', 'still cannot enter'),
        ('gate', 'requires  pass', 'gate', 'requires pass'),
        ('Door A', 'requires pass', 'Door B', 'requires pass'),
    ]
    for p1, l1, p2, l2 in distinct_pairs:
        items = [
            Prerequisite(place=p1, limitation=l1, evidence='one'),
            Prerequisite(place=p2, limitation=l2, evidence='two'),
        ]
        assert len(dedupe_prerequisites(items)) == 2, (p1, l1, p2, l2)

    # Only outer whitespace is trimmed; exact same place + limitation refreshes order and evidence.
    strategy = Strategy()
    strategy.remember_limits({
        'history': [
            {'place': 'Door A', 'limitation': 'requires pass', 'evidence': 'ev1'},
            {'place': 'Door B', 'limitation': 'requires pass', 'evidence': 'ev2'},
            {'place': '  Door A  ', 'limitation': '  requires pass  ', 'evidence': 'ev3'},
            {'place': 'Door A', 'limitation': '   ', 'evidence': 'ignored'},
        ]
    })
    assert [(p.place, p.limitation, p.evidence) for p in strategy.prerequisites] == [
        ('Door B', 'requires pass', 'ev2'),
        ('Door A', 'requires pass', 'ev3'),
    ]


def test_remember_limits_preserves_prior_evidence_if_refresh_has_empty_evidence():
    strategy = Strategy()
    strategy.remember_limits({
        'history': [
            {'place': 'gate', 'limitation': 'locked', 'evidence': 'iron bar visible'},
            {'place': 'hall', 'limitation': 'dark', 'evidence': 'no torch'},
            {'place': 'gate', 'limitation': 'locked', 'evidence': ''},
        ]
    })
    assert [(p.place, p.limitation, p.evidence) for p in strategy.prerequisites] == [
        ('hall', 'dark', 'no torch'),
        ('gate', 'locked', 'iron bar visible'),
    ]


def test_loaded_legacy_archive_and_live_selection_dedupe_without_mutating_disk(tmp_path):
    legacy_items = [
        Prerequisite(place=f'place-{i}', limitation=f'limit-{i}', evidence=f'ev-{i}')
        for i in range(6)
    ] + [
        Prerequisite(place='arena', limitation='此处无法使用召唤类影之武装', evidence='ev-44'),
        Prerequisite(place='arena', limitation='此处无法使用召唤类影之武装', evidence='ev-45'),
        Prerequisite(place='arena', limitation='画面下方仍显示“此处无法使用召唤类影之武装”。', evidence='ev-46'),
        Prerequisite(place='arena', limitation='此处无法使用召唤类影之武装', evidence='ev-47'),
        Prerequisite(place='stairs', limitation='blocked by pillar', evidence='ev-48'),
        Prerequisite(place='roof', limitation='no boss bar', evidence='ev-49'),
    ]
    assert len(legacy_items) == 12

    in_memory = Strategy()
    in_memory.prerequisites.extend(legacy_items[:10])
    live_recent = in_memory.context([])['previous_requirements']
    assert [(item['place'], item['limitation'], item['evidence']) for item in live_recent] == [
        ('place-5', 'limit-5', 'ev-5'),
        ('arena', '画面下方仍显示“此处无法使用召唤类影之武装”。', 'ev-46'),
        ('arena', '此处无法使用召唤类影之武装', 'ev-47'),
    ]
    nav = Navigator(lambda: None, Event(), 'goal', in_memory)
    assert len(nav.context['prerequisites']) == 8
    assert nav.context['prerequisites'][-1]['evidence'] == 'ev-47'

    archive = Archive(tmp_path / 'bindings', 'app-a')
    journal = Journal(application='app-a', latest=193, plan=None, reviews=[], references=[],
                      prerequisites=legacy_items)
    write_record(archive.path, journal)
    before_bytes = archive.path.read_bytes()

    restored = Strategy()
    archive.restore(restored)

    assert archive.path.read_bytes() == before_bytes
    assert len(restored.prerequisites) == 10
    assert restored.prerequisites[6].limitation == '画面下方仍显示“此处无法使用召唤类影之武装”。'
    assert restored.prerequisites[7].evidence == 'ev-47'
    assert [p['place'] for p in restored.context([])['previous_requirements']] == ['arena', 'stairs', 'roof']

    saved_arc = Archive(tmp_path / 'saved' / 'bindings', 'app-a')
    saved_arc.save(restored)
    reloaded = Strategy()
    saved_arc.restore(reloaded)
    assert list(reloaded.prerequisites) == list(restored.prerequisites)

    reloaded.remember_limits({'history': [{'place': 'bridge', 'limitation': 'broken', 'evidence': 'ev-50'}]})
    assert len(reloaded.prerequisites) == 11
    assert reloaded.prerequisites[0].place == 'place-0'

    other = Strategy()
    Archive(tmp_path / 'bindings', 'app-b').restore(other)
    assert not other.prerequisites
