from threading import Event
import json
from types import SimpleNamespace

import pytest

from src.computer_use.contracts import ComputerUseError
from src.computer_use.fast_actor.advice_contracts import Advice
from src.computer_use.fast_actor.advisory import ParallelAdvisor
from src.computer_use.fast_actor.contracts import FastActorConfig
from src.computer_use.fast_actor.runtime import (
    ActiveDesktopRun, create_advisor, register_active_run, unregister_active_run, update_advisor_references,
)
from src.computer_use.realtime.drive import Drive, DriveScheduler
from src.runtime_cancellation import CancellationRequested


class Strategy:
    def __init__(self):
        self.started = Event()
        self.release = Event()
        self.closed = Event()
        self.calls = []

    def advise(self, **kwargs):
        self.calls.append(kwargs)
        self.started.set()
        assert self.release.wait(3)
        if kwargs['cancel'].is_set():
            raise CancellationRequested('interrupted')
        return Advice(note='check totals')

    def close(self):
        self.closed.set()


def tick(advisor, scope=(0, 1), live=False):
    return advisor.consult(scope=scope, goal='evaluate', steering=[], trace=['a'],
                           images=[('frame', 'image/jpeg', 'data')], cancel=Event(), live=live)


def finish_request(advisor):
    from time import monotonic, sleep
    advisor.client.release.set()
    deadline = monotonic() + 2
    while advisor._active and monotonic() < deadline:
        sleep(.002)
    assert not advisor._active


def test_tactical_advice_sees_deltas_and_the_last_delivered_strategy_without_mutating_input():
    from src.computer_use.fast_actor.progress import ProgressLedger
    client = Strategy()
    ledger = ProgressLedger(30)
    advisor = ParallelAdvisor(client, share_image=True, progress=ledger)
    tick(advisor, live=True)
    reading = {'frame': 20, 'state': 'active', 'presses': {'a': 1}}
    def review(event):
        sensors = dict(recent_reactions=[event])
        advisor.consult(scope=(0, 1), live=True, goal='evaluate', steering=[], trace=[], cancel=Event(),
                        images=[('frame', 'image/jpeg', 'abc')], controls=['a'], measuring=True, sensors=sensors)
        finish_request(advisor)
        assert sensors == {'recent_reactions': [event]}
        return json.loads(client.calls[-1]['prompt_text'])
    first = review(reading)
    assert first['sensors']['reaction_updates'] == [reading] and 'already_delivered' not in first
    repeated = review(reading)
    assert repeated['sensors']['reaction_updates'] == [] and repeated['already_delivered'] == 'check totals'
    updated = dict(reading, state='finished', observed_bars={'0': {'before': .4, 'after': .6}})
    assert review(updated)['sensors']['reaction_updates'] == [updated]
    advisor.replace_references('new evidence')
    after_update = review(updated)
    assert after_update['sensors']['reaction_updates'] == [updated] and 'already_delivered' not in after_update
    assert advisor.close()['progress']['credited_count'] == 0


@pytest.mark.parametrize('still_active', [True, False])
def test_local_measurement_uses_tactical_review_without_progress_credit(still_active):
    from src.computer_use.fast_actor.progress import ProgressLedger
    client = Strategy()
    ledger = ProgressLedger(None)
    advisor = ParallelAdvisor(client, share_image=True, progress=ledger)
    tick(advisor, live=True)
    args = dict(scope=(0, 1), live=True, goal='evaluate', steering=[], trace=[], cancel=Event())
    image = ('frame', 'image/jpeg', 'new')
    assert not advisor.consult(**args, controls=['w'], images=[image], measuring=True,
                               sensors={'bar_levels': {0: .5}})
    finish_request(advisor)
    assert client.calls[0]['images'] == [image]
    assert json.loads(client.calls[0]['prompt_text'])['sensors']['bar_levels'] == {'0': .5}
    assert not ledger.history
    note = advisor.consult(**args, images=[image], measuring=still_active)
    assert ('check totals' in note) == still_active
    stats = advisor.close()
    assert stats['reviews'][0]['tactical'] and stats['progress']['credited_count'] == 0
    if still_active:
        assert f"{stats['deliveries'][0]['age_ms']} ms old at review start" in note


@pytest.mark.parametrize('live', [False, True])
def test_advisor_does_not_block_or_preempt_input(live):
    client = Strategy()
    advisor = ParallelAdvisor(client, share_image=True)
    assert not tick(advisor, live=live)
    assert client.started.wait(2)
    assert not tick(advisor, live=live)
    assert len(client.calls) == 1 and client.calls[0]['images']
    finish_request(advisor)
    assert 'check totals' in tick(advisor, live=live)
    assert advisor.close()['delivered'] == 1
    assert client.closed.is_set()


@pytest.mark.parametrize('scope', [(1, 1), (0, 2)])
def test_new_steering_or_window_discards_old_advice(scope):
    advisor = ParallelAdvisor(Strategy(), share_image=False)
    tick(advisor)
    finish_request(advisor)
    assert advisor.client.calls[0]['images'] == []
    assert not tick(advisor, scope)
    assert advisor.close()['discarded'] == 1


def test_online_research_is_owner_scoped_and_does_not_steer_the_actor():
    advisor = ParallelAdvisor(Strategy(), share_image=True, reference_notes='old')
    run = ActiveDesktopRun('evaluate', advisor)
    run.task_id = 'task'
    register_active_run('me', run)
    try:
        tick(advisor)
        assert advisor.client.started.wait(2)
        for owner, task in [('other', 'task'), ('me', 'stale')]:
            with pytest.raises(ComputerUseError):
                update_advisor_references(owner, task, 'wrong')
        assert update_advisor_references('me', 'task', 'new') == 2
        assert not run.token.is_triggered
        assert not advisor.client.calls[0]['cancel'].is_set()
        finish_request(advisor)
        assert not tick(advisor)
        finish_request(advisor)
        assert [json.loads(c['prompt_text'])['reference_notes'] for c in advisor.client.calls] == ['old', 'new']
        assert 'check totals' in tick(advisor)
        stats = advisor.close()
        assert stats['discarded'] == stats['delivered'] == 1
        assert stats['reference_updates'] == [dict(revision=2, after=1)]
    finally:
        unregister_active_run('me', run)


def test_close_does_not_wait_for_advisor_and_signals_cancellation():
    client = Strategy()
    advisor = ParallelAdvisor(client, share_image=False)
    tick(advisor)
    assert client.started.wait(2)
    assert advisor.close()['cancelled'] == 1
    assert client.calls[0]['cancel'].is_set()
    client.release.set()
    assert client.closed.wait(2)
    assert not tick(advisor)


def test_auto_skips_guide_and_one_step_and_parallel_requires_owner():
    for cfg in [FastActorConfig(mode='guide'), FastActorConfig(max_steps=1)]:
        assert create_advisor(object(), cfg, 'auto')[1]['mode'] == 'off'
    with pytest.raises(ComputerUseError):
        create_advisor(object(), FastActorConfig(), 'parallel')
    owner = SimpleNamespace(provider_name='owner', config={'model': 'main'})
    advisor, meta = create_advisor(owner, FastActorConfig(), 'auto')
    assert meta['model'] == 'main' and not advisor.share_image
    advisor.close()


def test_fault_is_visible_and_does_not_stop_actor_or_retry():
    class Failed(Strategy):
        def advise(self, **kwargs):
            raise RuntimeError('private request details')

    advisor = ParallelAdvisor(Failed(), share_image=True)
    tick(advisor)
    finish_request(advisor)
    for _ in range(5):
        assert tick(advisor) == ''
    stats = advisor.close()
    assert stats['error'] == 'RuntimeError' and stats['requests'] == 1


def test_review_uses_post_navigation_image_but_does_not_delay_combat():
    scheduler = DriveScheduler(None, None, 0, SimpleNamespace())
    scheduler._policy_started_at = 1.
    scheduler.drive = Drive(view='pan', keys=[], yaw=500, pan_ms=300,
                            chunk={'steps': [{'control': 'w', 'duration_ms': 800}]})
    assert scheduler.awaiting_feedback_frame(1.04)
    assert scheduler.awaiting_feedback_frame(1.8)
    assert not scheduler.awaiting_feedback_frame(2.06)
    scheduler.drive = Drive(view='pan', keys=[], yaw=500, pan_ms=300)
    assert scheduler.awaiting_feedback_frame(1.1)
    assert not scheduler.awaiting_feedback_frame(1.56)
    scheduler.drive = Drive(view='pan', keys=[], button='mouse_left', yaw=500)
    assert not scheduler.awaiting_feedback_frame(1.04)
    scheduler.drive = Drive(view='pan', keys=['w'], yaw=500)
    assert not scheduler.awaiting_feedback_frame(1.04)
    scheduler.drive = Drive(view='pan', keys=[],
                            chunk={'steps': [{'control': 'mouse_left', 'at_ms': 380}]})
    assert scheduler.awaiting_feedback_frame(1.38)
    assert not scheduler.awaiting_feedback_frame(1.74)


def test_late_advice_is_not_delivered(monkeypatch):
    now = [0.]
    monkeypatch.setattr('src.computer_use.fast_actor.advisory.monotonic', lambda: now[0])
    advisor = ParallelAdvisor(Strategy(), share_image=True)
    tick(advisor, live=True)
    finish_request(advisor)
    now[0] = 11.
    assert not tick(advisor, live=True)
    assert advisor.close()['discarded'] == 1
