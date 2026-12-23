import json
from time import perf_counter
from types import SimpleNamespace as NS

import numpy as np
import pytest

from src.computer_use.fast_actor.learning import library
from src.computer_use.fast_actor.learning.archive import Archive, write_record
from src.computer_use.fast_actor.learning.bindings import ControlMemory, Page
from src.computer_use.fast_actor.learning.campaign import Campaign
from src.computer_use.fast_actor.learning.detector_store import RuleSet
from src.computer_use.fast_actor.learning.field_trials import Candidate, DetectorBank
from src.computer_use.fast_actor.learning.map_store import MapStore
from src.computer_use.fast_actor.learning.receipt import decisions_with_evidence, handoff
from src.computer_use.fast_actor.learning.replay import Score
from src.computer_use.fast_actor.learning.strategy import Strategy
from src.computer_use.fast_actor.model_routing import owner_endpoint
from src.computer_use.fast_actor.spatial import MapFeatures, MapMemory
from src.computer_use.fast_actor.turn_control import RunCancellation
from src.computer_use.human_guard import HumanInterruptToken
from src.computer_use.realtime.anticipation import Rule
from src.computer_use.realtime.policy import Box
from src.computer_use.realtime.visual_pattern import Design, Pattern
from tests.test_computer_use_binding_memory import pair, fact


def test_owner_uses_effective_turn():
    invocation = NS(provider_id='p', send_kwargs={'effort': 'low'}, mapping=NS(send={'reasoning_effort': 'effort'}))
    a = NS(provider_name='p', config=dict(model='m', reasoningEffort='high'), _agent_invocation=invocation)
    assert owner_endpoint(a).effort == 'low'
    assert a.config['reasoningEffort'] == 'high'


def test_isolated_animation_can_teach_control_without_objective_progress():
    memory = ControlMemory('app', None)
    memory.record(pair('z'), [fact()], effect='unchanged')
    assert memory.context(['z'])
    memory.record(pair('x', 'z'), [fact('x')], effect='unchanged')
    assert not memory.context(['x'])


def test_application_archive_shares_learning_and_isolates_other_applications(tmp_path):
    a = Archive(tmp_path/'bindings', 'app')
    prior = Strategy()
    prior.places.append('hall')
    prior.curriculum.pending_teachings.append('golden bar is stamina')
    a.save(prior)
    restored = Strategy()
    Archive(tmp_path/'bindings', 'app').restore(restored)
    assert list(restored.places) == ['hall']
    assert restored.curriculum.pending_teachings == ['golden bar is stamina']
    # Restoring twice when lessons is empty must not duplicate collections.
    Archive(tmp_path/'bindings', 'app').restore(restored)
    assert list(restored.places) == ['hall']
    other = Strategy()
    Archive(tmp_path/'bindings', 'different').restore(other)
    assert not other.places and not other.curriculum.pending_teachings


def test_consolidate_legacy_missions_merges_by_application_and_backs_up(tmp_path):
    from scripts.migrate_computer_use import consolidate_legacy_missions
    from src.computer_use.fast_actor.learning.teaching import Mechanic
    app = 'b'*64
    missions = tmp_path/'missions'
    missions.mkdir(parents=True)
    first = dict(application=app, mission='main story', latest=58, plan=None, tracked=None, markers=[],
                 reviews=[], references=[], meter=None, journeys=[], prerequisites=[], incidents=[],
                 rules=None, cue_examples=[], entry_examples=[], places=['gate', 'hall'],
                 curriculum=dict(pending_teachings=['stamina bar'], rules=[]))
    second = dict(application=app, mission='beat boss', latest=2, plan=None, tracked=None, markers=[],
                  reviews=[], references=[], meter=None, journeys=[], prerequisites=[], incidents=[],
                  rules=None, cue_examples=[], entry_examples=[], places=['courtyard'],
                  curriculum=dict(pending_teachings=[], rules=[
                      Mechanic(number=1, hypothesis='guard breaks when empty', experiment='block at 0',
                               criterion='stagger', intent='observe', control=None).model_dump()]))
    p1 = missions/'111.json'
    p2 = missions/'222.json'
    p1.write_text(json.dumps(first), encoding='utf-8')
    p2.write_text(json.dumps(second), encoding='utf-8')
    report = consolidate_legacy_missions(tmp_path)
    assert len(report) == 1 and report[0]['latest'] == 60
    assert not list(missions.glob('*.json'))
    assert len(list((tmp_path/'history'/'missions').glob('*.json'))) == 2
    loaded = Strategy()
    Archive(tmp_path/'bindings', app).restore(loaded)
    assert loaded.number == 60
    assert list(loaded.places) == ['gate', 'hall', 'courtyard']
    assert loaded.curriculum.pending_teachings == ['stamina bar']
    assert len(loaded.curriculum.rules) == 1 and loaded.curriculum.rules[0].hypothesis == 'guard breaks when empty'


def test_import_and_edit_conflict(tmp_path, monkeypatch):
    root = tmp_path/'space-test'
    monkeypatch.setattr(library, 'project_root', lambda: root)
    src = tmp_path/'original'
    app = 'a'*64
    page = Page(application=app, bindings=[fact()])
    write_record(src/'bindings'/f'{app}.json', page)
    assert library.import_profile(src, root)[0]['written']
    assert not library.import_profile(src, root)[0]['written']
    row = library.inventory()['records'][0]
    req = library.Mutation(kind='bindings', key=app, space='test', revision=row['revision'],
                           action='correct', index=0, meaning='New')
    library.change(req)
    assert library.inventory()['records'][0]['bindings'][0]['meaning'] == 'New'
    assert list((root/'history'/'bindings').glob('*.json'))
    with pytest.raises(ValueError, match='changed'):
        library.change(req)


def test_detector_roundtrip_keeps_shadow_status():
    design = Design(subject='bar', method='resource_loss', example=3, contact=7, prediction='second loss',
                    object_box=None, search=None, hue=None)
    c = Candidate(Rule(1, Pattern(design), 'drop', 0.2, 900, 120, 500),
                  Score((210,), (3,), (), (), (), 1, 4000), 'training')
    stored = RuleSet.capture(DetectorBank([c], 1))
    bank = RuleSet.model_validate_json(stored.model_dump_json()).restore()
    assert not bank.eligible and bank.rules == (c.rule,)


def test_incident_survives_unrelated_final_scene(tmp_path):
    strategy = Strategy()
    note = dict(state='danger', evidence_frame=12, evidence='drop', response_effect='late',
                next_test='check timing', verify='compare')
    strategy.remember_incidents([dict(status='adopted', lesson=note), dict(status='failed')])
    strategy.remember_limits(dict(history=[dict(place='door', limitation='requires pass', evidence='locked')]))
    archive = Archive(tmp_path/'bindings', 'demo')
    archive.save(strategy)
    fresh = Strategy()
    archive.restore(fresh)
    assert 'requires pass' in fresh.visual_prompt([])
    assert len(fresh.incidents) == 1 and 'check timing' in fresh.visual_prompt([])


def test_map_restoration_does_not_claim_a_current_location(tmp_path):
    maps = MapMemory()
    p = np.array([10., 12.])
    surface = MapFeatures(p, None, np.zeros((5, 2)), np.zeros((5, 32), np.uint8),
                          Box(x=0, y=0, width=50, height=50), np.ones((25, 25), np.float32),
                          visits=(('door', p),))
    maps.restore({'floor': surface})
    path = tmp_path/'map.json'
    MapStore.save(path, maps)
    fresh = MapMemory()
    assert MapStore.load(path, fresh) == ['floor']
    assert fresh.latest() is None
    assert fresh.snapshot()['floor'].itinerary() == surface.itinerary()


def test_untimed_campaign_still_obeys_external_cancel(monkeypatch):
    from threading import Event
    from src.computer_use.fast_actor import turn_control
    from src.runtime_cancellation import CancellationRequested
    source = Event()
    run = RunCancellation(source, HumanInterruptToken())
    monkeypatch.setattr(turn_control, 'perf_counter', lambda: 10**12)
    assert not run.is_set()
    run.check()
    source.set()
    assert run.is_set()
    with pytest.raises(CancellationRequested):
        run.check()


def test_read_only_grace_never_extends_input_or_bypasses_cancel():
    token = HumanInterruptToken()
    c = object.__new__(Campaign)
    c.cancel = RunCancellation(None, token)
    attempt = RunCancellation(c.cancel, token, perf_counter()-1)
    c.run = NS(token=token, steering=NS(revision=1))
    c.steering, c.options = 1, NS(round_sec=5)
    actor = NS(attempt=NS(episode=NS(frames=[1])))
    result = NS(status='stopped', interrupt_reason='round_deadline')
    review = RunCancellation(c.cancel, token, perf_counter()+60)
    assert not c.cancel.is_set() and attempt.is_set() and c._can_review(actor, result, {}, review_cancel=review) is None
    token.trigger('double_escape', 'stop')
    assert c._can_review(actor, result, {}, review_cancel=review) == 'double_escape'


def test_summary_differentiates_prior_lessons_from_current_advice():
    actions = [dict(decision=i, lesson=9, subsequent_credited=i == 1, subsequent_evidence='landmark')
               for i in range(1, 6)]
    actions.append(dict(decision=6, adopted=True, advice_source=5))
    examples = decisions_with_evidence(actions)
    first = examples['prior_reviews'][0]
    assert {k: first[k] for k in actions[0]} == actions[0]
    assert first['subsequent_timing']['relation'] == 'insufficient_timing'
    assert first['subsequent_timing']['reason'] == 'no_policy_dispatch'
    assert len(examples['prior_reviews']) == 2 and examples['live_advice'] == actions[-1:]


def test_report_retains_detail_locally(tmp_path):
    r = dict(summary='verified failure', input_events=['x'*65000], trace=['test'], screenshots=['picture'],
             assistance={}, learning=dict(loaded=dict(application='a'*64), rounds=[], stop='blocked'))
    brief = handoff(r, tmp_path)
    assert len(json.dumps(brief)) < 2000 and brief['screenshots'] == ['picture']
    saved = json.loads(next((tmp_path/'runs').rglob('*.json')).read_bytes())
    assert 'screenshots' not in saved and saved['input_events'] == r['input_events']
