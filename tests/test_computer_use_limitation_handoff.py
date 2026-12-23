"""Regression tests for real ProgressLedger limitation identity and cross-round handoff."""
from __future__ import annotations

from contextlib import nullcontext
from types import SimpleNamespace as NS

from src.computer_use.fast_actor.learning.archive import Archive
from src.computer_use.fast_actor.learning.attempt import Attempt
from src.computer_use.fast_actor.learning.bindings import ControlMemory
from src.computer_use.fast_actor.learning.campaign import Campaign
from src.computer_use.fast_actor.learning.contracts import LearningOptions
from src.computer_use.fast_actor.learning.goal_verification import run_goal_verification
from src.computer_use.fast_actor.learning.mission_evidence import MissionEvidence
from src.computer_use.fast_actor.learning.strategy import Strategy
from src.computer_use.fast_actor.progress import EffectReview, ProgressLedger
from src.computer_use.fast_actor.turn_control import RunCancellation
from src.computer_use.human_guard import HumanInterruptToken


def _observe(ledger: ProgressLedger, index: int, *, scope=('app',), control='w', data=None):
    return ledger.observe(scope, index, ('screen', 'image/jpeg', data or str(index)), [control] if control else [], True)


def _review(*, place='arena', effect='unchanged', limitation='', evidence='visible', milestone='',
            goal_progress=None, affected_subject=None):
    if goal_progress is None:
        goal_progress = 'advances_goal' if milestone else ('unclear' if effect == 'uncertain' else 'neutral')
    if affected_subject is None:
        affected_subject = ('route_or_stage' if effect == 'crossed'
                            else 'goal_target' if effect in ('verified_action', 'objective_changed')
                            else 'unclear' if effect == 'uncertain' else 'unrelated_or_view')
    return EffectReview(
        place=place,
        revisit=None,
        effect=effect,
        goal_progress=goal_progress,
        affected_subject=affected_subject,
        limitation=limitation,
        evidence=evidence,
        milestone=milestone,
        note='',
    )


def test_progress_ledger_preserves_same_limitation_across_places_and_past_history_window():
    ledger = ProgressLedger(None)
    _observe(ledger, 1, control=None)
    ledger.record(_observe(ledger, 2, control='e'), _review(
        place='north', effect='verified_action', limitation='denied', evidence='visible-2', milestone='checked north',
    ))
    ledger.record(_observe(ledger, 3, control='e'), _review(
        place='south', limitation='denied', evidence='visible-3',
    ))

    # Same wording at two different places must coexist in both live context and cross-round handoff.
    assert ledger.context()['earlier_limitations'] == [
        {'view': 2, 'place': 'north', 'message': 'denied'},
        {'view': 3, 'place': 'south', 'message': 'denied'},
    ]
    s3 = Strategy()
    s3.remember(ledger.report())
    assert [(p.place, p.limitation, p.evidence) for p in s3.prerequisites] == [
        ('north', 'denied', 'visible-2'),
        ('south', 'denied', 'visible-3'),
    ]

    # Re-observing north refreshes both live and handoff order/evidence without overwriting south.
    ledger.record(_observe(ledger, 4, control='e'), _review(
        place='north', limitation='denied', evidence='visible-4',
    ))
    assert ledger.context()['earlier_limitations'] == [
        {'view': 3, 'place': 'south', 'message': 'denied'},
        {'view': 4, 'place': 'north', 'message': 'denied'},
    ]

    # Advance past the 24-entry history window; history remains capped at 24 and has zero limitations.
    for i in range(5, 30):
        ledger.record(_observe(ledger, i), _review(place=f'corridor-{i}', evidence=f'visible-{i}'))

    report_29 = ledger.report()
    assert len(report_29['history']) == 24
    assert report_29['history'][0]['after'] == 6
    assert not any(row.get('limitation') for row in report_29['history'])
    assert report_29['confirmed_results'] == [{'index': 2, 'milestone': 'checked north'}]
    assert ledger.context()['earlier_limitations'] == [
        {'view': 3, 'place': 'south', 'message': 'denied'},
        {'view': 4, 'place': 'north', 'message': 'denied'},
    ]

    s29 = Strategy()
    s29.remember(report_29)
    assert [(p.place, p.limitation, p.evidence) for p in s29.prerequisites] == [
        ('south', 'denied', 'visible-3'),
        ('north', 'denied', 'visible-4'),
    ]


def test_progress_ledger_retains_r165_style_early_limitations_across_distinct_places():
    ledger = ProgressLedger(None)
    _observe(ledger, 1, control=None)
    scripted = {
        14: ('木楼木板墙外', '木格门旁的红色交互提示消失，未见门开启或角色进入', 'ev-14'),
        55: ('福字木门旁', '此处无法使用召唤类影之武装', 'ev-55'),
        57: ('福字木门旁落叶宽石阶', '屏幕提示“此处无法使用召唤类影之武装”', 'ev-57'),
        68: ('棚旁竹栅前', '此处无法使用召唤类影之武装', 'ev-68'),
        69: ('棚旁竹栅前', '此处无法使用召唤类影之武装', 'ev-69'),
    }
    for i in range(2, 96):
        if i in scripted:
            place, limit, ev = scripted[i]
            ledger.record(_observe(ledger, i), _review(place=place, limitation=limit, evidence=ev))
        else:
            ledger.record(_observe(ledger, i), _review(place='石阶', evidence=f'ev-{i}'))

    report = ledger.report()
    assert len(report['history']) == 24
    assert report['history'][0]['after'] == 72
    assert not any(row.get('limitation') for row in report['history'])

    strategy = Strategy()
    strategy.remember(report)
    assert [(p.place, p.limitation, p.evidence) for p in strategy.prerequisites] == [
        ('木楼木板墙外', '木格门旁的红色交互提示消失，未见门开启或角色进入', 'ev-14'),
        ('福字木门旁', '此处无法使用召唤类影之武装', 'ev-55'),
        ('福字木门旁落叶宽石阶', '屏幕提示“此处无法使用召唤类影之武装”', 'ev-57'),
        ('棚旁竹栅前', '此处无法使用召唤类影之武装', 'ev-69'),
    ]


def test_progress_ledger_objective_changed_clears_live_and_scope_switch_isolates_handoff():
    ledger = ProgressLedger(None)
    _observe(ledger, 1, scope=('scope-a',), control=None)
    ledger.record(_observe(ledger, 2, scope=('scope-a',)), _review(
        place='north', limitation='denied', evidence='ev-2',
    ))
    ledger.record(_observe(ledger, 3, scope=('scope-a',)), _review(
        place='south', limitation='denied', evidence='ev-3',
    ))
    ledger.record(_observe(ledger, 4, scope=('scope-a',), control='e'), _review(
        place='hall', effect='objective_changed', evidence='stage advanced', milestone='stage 2',
    ))

    # Verified objective_changed clears live reminders and they never reappear on later views.
    assert 'earlier_limitations' not in ledger.context()
    ledger.record(_observe(ledger, 5, scope=('scope-a',)), _review(place='hall', effect='view_only', evidence='pan'))
    assert 'earlier_limitations' not in ledger.context()

    ledger.record(_observe(ledger, 6, scope=('scope-a',)), _review(
        place='east', limitation='sealed', evidence='ev-6',
    ))
    assert ledger.context()['earlier_limitations'] == [{'view': 6, 'place': 'east', 'message': 'sealed'}]

    # Cross-round handoff preserves chronological scope observations without re-feeding history out of order.
    strategy_a = Strategy()
    strategy_a.remember(ledger.report())
    assert [(p.place, p.limitation, p.evidence) for p in strategy_a.prerequisites] == [
        ('north', 'denied', 'ev-2'),
        ('south', 'denied', 'ev-3'),
        ('east', 'sealed', 'ev-6'),
    ]

    # Switching scope clears live reminders, handoff limitations, and confirmed_results completely.
    _observe(ledger, 7, scope=('scope-b',), control=None)
    assert 'earlier_limitations' not in ledger.context()
    report_b = ledger.report()
    assert report_b['limitations'] == []
    assert report_b['confirmed_results'] == []
    strategy_b = Strategy()
    strategy_b.remember(report_b)
    assert list(strategy_b.prerequisites) == []


def test_progress_ledger_reuses_12_slot_capacity_and_refreshes_without_evicting_others():
    ledger = ProgressLedger(None)
    _observe(ledger, 1, control=None)
    for i in range(13):
        ledger.record(_observe(ledger, i + 2), _review(
            place=f'place-{i}', limitation=f'limit-{i}', evidence=f'ev-{i}',
        ))
    assert len(ledger.report()['limitations']) == 12
    assert [row['place'] for row in ledger.report()['limitations']][:2] == ['place-1', 'place-2']

    # Refreshing place-1 moves it to the most-recent end with prior evidence preserved when empty.
    ledger.record(_observe(ledger, 20), _review(place='place-1', limitation='limit-1', evidence=''))
    handed = ledger.report()['limitations']
    assert len(handed) == 12
    assert handed[0]['place'] == 'place-2'
    assert handed[-1] == {'view': 20, 'place': 'place-1', 'limitation': 'limit-1', 'evidence': 'ev-1'}


def test_supported_handoff_branches_deliver_early_limitations_past_history_window(tmp_path):
    def make_progress_report(place: str, limit: str, ev: str) -> dict:
        ledger = ProgressLedger(None)
        _observe(ledger, 1, control=None)
        ledger.record(_observe(ledger, 2), _review(place=place, limitation=limit, evidence=ev))
        for i in range(3, 30):
            ledger.record(_observe(ledger, i), _review(place=f'hall-{i}', evidence=f'step-{i}'))
        report = ledger.report()
        assert len(report['history']) == 24 and not any(r.get('limitation') for r in report['history'])
        return report

    def make_campaign_harness(app: str):
        archive = Archive(tmp_path / 'bindings', app)
        strategy, bindings, options = Strategy(), ControlMemory(app, None), LearningOptions(rounds=2)
        token = HumanInterruptToken()
        cancel = RunCancellation(None, token)
        camp = object.__new__(Campaign)
        camp.__dict__.update(
            options=options, config=NS(max_steps=None, review_grace_sec=30),
            run=NS(goal='reach courtyard', token=token, steering=NS(revision=1)),
            cancel=cancel, review_cancel=RunCancellation(cancel, token), steering=1,
            scene=NS(controls=frozenset(['w', 'e'])), bindings=bindings, strategy=strategy,
            archive=archive, revision=1, map_path=None, guide=None, query=None,
            lookups=[], rounds=[], steps=0, calls=0, stop=None,
            memory=NS(
                routes=lambda _scene: NS(export_records=lambda limit=48: []),
                save_strategy=lambda _rev, strat, archive=None: archive.save(strat) if archive else None,
            ),
        )
        attempt = Attempt(options, strategy, bindings, archive=archive)
        attempt.navigator = NS(close=lambda: [])
        attempt.analyst = NS(close=lambda grace_sec=0.0: [], collect_after_play=lambda _ep, _st: None)
        attempt.evidence = MissionEvidence(None, ())
        attempt.tutor = attempt.episode = None
        actor = NS(attempt=attempt, human_guard=NS(session=lambda *a, **kw: nullcontext()))
        return camp, actor, archive

    # 1. Foreground-changed handoff branch (Campaign.complete).
    camp_fg, actor_fg, arc_fg = make_campaign_harness('app-fg')
    fg_result = NS(
        status='stopped', interrupt_reason='foreground_changed', summary='window lost',
        elapsed_ms=10, llm_turns=1, steps_executed=1, turn_timings=[],
    )
    camp_fg.complete(actor_fg, fg_result, {'progress': make_progress_report('gate-fg', 'locked-fg', 'ev-fg')}, lambda: None)
    reloaded_fg = Strategy()
    arc_fg.restore(reloaded_fg)
    assert [(p.place, p.limitation, p.evidence) for p in reloaded_fg.prerequisites] == [('gate-fg', 'locked-fg', 'ev-fg')]

    # 2. Normal review handoff branch (Campaign.complete persists progress before model review).
    camp_rev, actor_rev, arc_rev = make_campaign_harness('app-rev')
    actor_rev.attempt.episode = NS(frames=[1], trails=NS(completed=[]))
    rev_result = NS(
        status='stalled', interrupt_reason='no_progress', summary='stalled',
        elapsed_ms=10, llm_turns=1, steps_executed=1, turn_timings=[],
    )
    camp_rev.complete(
        actor_rev, rev_result,
        {'progress': make_progress_report('gate-rev', 'locked-rev', 'ev-rev')},
        lambda: (_ for _ in ()).throw(RuntimeError('offline stop after persist')),
    )
    reloaded_rev = Strategy()
    arc_rev.restore(reloaded_rev)
    assert [(p.place, p.limitation, p.evidence) for p in reloaded_rev.prerequisites] == [('gate-rev', 'locked-rev', 'ev-rev')]

    # 3. Goal-verification handoff branch (run_goal_verification on completed claim).
    camp_gv, actor_gv, arc_gv = make_campaign_harness('app-gv')
    gv_result = NS(status='completed', interrupt_reason=None, summary='claimed done', final_observation=None)
    run_goal_verification(
        campaign=camp_gv, actor=actor_gv, result=gv_result,
        metadata={'progress': make_progress_report('gate-gv', 'locked-gv', 'ev-gv')},
        review_client=lambda: None, row={'round': 1},
    )
    reloaded_gv = Strategy()
    arc_gv.restore(reloaded_gv)
    assert [(p.place, p.limitation, p.evidence) for p in reloaded_gv.prerequisites] == [('gate-gv', 'locked-gv', 'ev-gv')]
