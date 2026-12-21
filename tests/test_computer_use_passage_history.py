"""An observed return is useful navigation evidence, without duplicate progress or input replay."""
from threading import Event

import cv2
import numpy as np

from src.computer_use.fast_actor.learning.mission_evidence import MissionEvidence, TrackedObjective
from src.computer_use.fast_actor.learning.navigation import Navigator
from src.computer_use.fast_actor.learning.strategy import Strategy
from src.computer_use.fast_actor.progress import ProgressLedger
from tests.test_computer_use_mission_planning import Planner, wait_for_reply
from tests.test_computer_use_progress import observe, review


def test_visited_crossings_record_a_loop_without_progress_and_keep_person_attribution():
    ledger = ProgressLedger(None)
    facts = MissionEvidence(None)
    observe(ledger, 1)
    for i, name in enumerate(('gate', 'hill', 'gate'), 2):
        ledger.record(observe(ledger, i), review(place=name, milestone=name))
        event = ledger.history[-1].copy()
        if i == 4:
            event.update(player_assisted=True, attribution='mixed')
        facts.record(event, None)
    snapshot = facts.snapshot()
    assert ledger.report()['credited_count'] == 2
    assert [i['node'] for i in snapshot.path['return_segment']] == [2, 3, 2]
    assert [i['credited'] for i in snapshot.traversals] == [True, True, False]
    assert snapshot.path['arrivals'][-1]['attribution'] == 'mixed'
    assert snapshot.path['arrivals'][-1]['previous_arrival'] == 2
    ledger.record(observe(ledger, 5, 'move_relative'), review(place='gate'))
    facts.record(ledger.history[-1], None)
    assert snapshot.path == facts.snapshot().path
    ledger.record(observe(ledger, 6), review('maintenance', place='menu', milestone=''))
    facts.record(ledger.history[-1], TrackedObjective(title='Other', step='go', marker='text'))
    assert facts.snapshot().path is None and snapshot.path


def test_planner_receives_current_attempt_images_even_when_no_new_milestone_is_earned():
    strategy = Strategy()
    client = Planner()
    nav = Navigator(lambda: client, Event(), 'goal', strategy)
    pictures = {i:cv2.imencode('.jpg', np.full((40, 64, 3), 50*i, np.uint8))[1].tobytes() for i in (1, 2)}
    row = dict(before=1, after=2, effect='crossed', live=True, observed_passage=True, credited=False,
               place='landing', evidence='back at railing', attribution='player')
    strategy.atlas.observe(dict(history=[row]), pictures)
    try:
        nav.consult(3, [], [], facts=MissionEvidence(None).snapshot())
        assert client.started.wait(1)
        sent = client.requests[0]['images']
        assert len(sent) == 2 and 'BEFORE' in sent[0][0] and 'AFTER' in sent[1][0]
        assert all('no progress credit' in image[0] and 'player' in image[0] for image in sent)
        strategy.atlas.observe(dict(history=[dict(row, place='next')]), pictures)
        assert len(sent) == 2 and len(strategy.atlas.images()) == 4
        assert not strategy.atlas.views
    finally:
        client.finish.set()
        wait_for_reply(nav)
        nav.close()


def test_frozen_view_or_unobserved_outcome_never_adds_a_return():
    ledger = ProgressLedger(None)
    facts = MissionEvidence(None)
    observe(ledger, 1, data='same')
    ledger.record(observe(ledger, 2, data='same'), review())
    facts.record(ledger.history[-1], None)
    assert facts.snapshot().path is None
    ledger.record(observe(ledger, 3), review('obstructed', place='blocked'))
    facts.record(ledger.history[-1], None)
    assert facts.snapshot().path is None
