"""Navigation questions persist as hypotheses and must cite post-delivery checks."""
import json
from threading import Event

from jsonschema import Draft202012Validator
import pytest

from src.computer_use.fast_actor.learning.mission_evidence import MissionEvidence, TrackedObjective
from src.computer_use.fast_actor.learning.navigation import (
    CheckedCourse,
    CheckedResearchCourse,
    Course,
    Navigator,
    ResearchCourse,
    constrain_public_question_schema,
    plan_schema_constraints,
)
from src.computer_use.fast_actor.learning.route_probes import (
    Assessment,
    InvalidCheck,
    RouteProbes,
    extract_probe_evidence,
)
from src.computer_use.fast_actor.learning.strategy import Strategy
from tests.test_computer_use_mission_planning import Planner, wait_for_reply


def event(index, **data):
    return dict(dict(after=index, effect='obstructed', credited=False, place='arch',
                     evidence='fixed bars block the opening', controls=['forward']), **data)


def _assert_strict_provider_schema(node: object) -> None:
    if isinstance(node, dict):
        for forbidden in ('oneOf', 'allOf', 'if', 'then', 'else', 'dependentSchemas', 'not', 'const'):
            assert forbidden not in node, f'unsupported strict keyword {forbidden}'
        if '$ref' in node:
            assert list(node) == ['$ref'], f'non-standalone $ref: {node}'
        if 'enum' in node:
            assert isinstance(node['enum'], list) and len(node['enum']) > 0
            assert all(v is not None for v in node['enum'])
        if node.get('type') == 'object':
            assert node.get('additionalProperties') is False
            props = node.get('properties', {})
            assert set(node.get('required', ())) == set(props)
            for prop in props.values():
                if isinstance(prop, dict):
                    assert 'default' not in prop
        for value in node.values():
            _assert_strict_provider_schema(value)
    elif isinstance(node, list):
        for value in node:
            _assert_strict_provider_schema(value)


def _course_doc(check: dict, *, public_question=None, include_research: bool = False) -> dict:
    doc = dict(status='reorient', evidence='observed gate', objective='try side path', verify='open door', check=check)
    if include_research:
        doc['public_question'] = public_question
    return doc


def test_open_question_retained_for_followup_never_becomes_a_confirmed_route():
    facts = MissionEvidence(None)
    facts.record(event(2), None)
    client = Planner()
    calls = []
    def answer(name, schema, *args, **kw):
        body = json.loads(kw['prompt_text'])
        calls.append(body)
        if len(calls) == 1:
            assert kw.get('constrain') is None
            return schema(status='uncertain', objective='Can one cross the arch?', verify='see beyond bars',
                          evidence='arch')
        if len(calls) == 2:
            assert schema is CheckedCourse and callable(kw.get('constrain'))
            return schema(status='reorient', objective='inspect alternative', verify='another opening',
                           evidence='fixed bars', check=dict(outcome='contradicted', view=3, reason='bars'))
        assert schema is CheckedCourse and callable(kw.get('constrain'))
        return schema(status='on_course', objective='inspect side passage', verify='see terraces', evidence='gap',
                      check=dict(outcome='untested', view=None, reason='no new readings'))
    client.structured_review = answer
    nav = Navigator(lambda: client, Event(), 'mission', Strategy())
    def consult(i):
        return nav.consult(i, [], [], facts=facts.snapshot())
    try:
        consult(1)
        wait_for_reply(nav)
        assert consult(2)['state'] == 'probe_delivered'
        assert not nav.stage and nav.probes.current['delivered'] == 2
        facts.record(event(3, player_assisted=True, attribution='mixed', limitation='locked from inside'), None)
        assert consult(3) is None
        consult(4)
        wait_for_reply(nav)
        next_ = consult(5)
        assert next_['previous_probe']['source'] == 1
        assert next_['previous_probe']['attribution'] == 'mixed'
        assert nav.stage['course']['objective'] == 'inspect alternative'
        assert nav.probes.current['source'] == 4 and nav.probes.current['status'] == 'reorient'
        assert calls[1]['open_probe']['question'] == 'Can one cross the arch?'
        assert [v['index'] for v in calls[1]['probe_results']] == [3]
        assert calls[1]['probe_results'][0]['limitation'] == 'locked from inside'
        assert calls[1]['probe_results'][0]['actor_controls'] == ['forward']
        consult(7)
        wait_for_reply(nav)
        assert calls[-1]['route_checks'][0]['outcome'] == 'contradicted'
        assert calls[-1]['open_probe']['question'] == 'inspect alternative'
        assert calls[-1]['probe_results'] == []
        facts.record(event(8), TrackedObjective(title='new', step='find flag', marker='check'))
        consult(8)
        assert not nav.probes.recent
    finally:
        nav.close()


def test_unverified_result_cannot_trigger_research_or_retire_the_open_question():
    facts = MissionEvidence(None)
    sent = []
    client = Planner()
    def answer(name, schema, *args, **kw):
        if schema is CheckedResearchCourse:
            return schema(status='next_stage', objective='enter', evidence='earlier', verify='trees',
                          public_question=0, check=dict(outcome='supported', view=2, reason='old statement'))
        return schema(status='uncertain', objective='gate?', evidence='old', verify='trees', public_question=None)
    client.structured_review = answer
    nav = Navigator(lambda: client, Event(), 'goal', Strategy(), questions=['guide'], research=sent.append)
    facts.record(event(2), None)
    for i in (1, 2, 4, 5):
        nav.consult(i, [], [], facts=facts.snapshot())
        wait_for_reply(nav)
    assert not sent and nav.probes.current and nav.probes.current['source'] == 1
    last = nav.close()[-1]
    assert last['state'] == 'failed' and last['retryable'] and 'pre-delivery' in last['error']


@pytest.mark.parametrize('outcome,view', [('supported', None), ('contradicted', 7), ('untested', 7),
                                         ('inconclusive', 4)])
def test_inconclusive_views_do_not_support_decisive_conclusions(outcome, view):
    data = dict(probe_results=[dict(index=7, effect='uncertain', evidence='unclear')],
                open_probe=dict(source=2, delivered=3, question='route?'))
    with pytest.raises(InvalidCheck):
        RouteProbes.assess(data, Assessment(outcome=outcome, view=view, reason='test'))
    assert RouteProbes.assess(data, Assessment(outcome='inconclusive', view=7,
                                               reason='occlusion'))['evidence'] == 'unclear'


@pytest.mark.parametrize('open_probe', [
    dict(source=10, question='gate?'),
    dict(source=10, delivered=None, question='gate?'),
    dict(source=10, delivered=9, question='gate?'),
    dict(source=0, delivered=1, question='gate?'),
])
def test_corrupted_open_probe_without_valid_delivery_is_rejected(open_probe):
    payload = dict(
        open_probe=open_probe,
        probe_results=[dict(index=1, effect='crossed', evidence='entered')],
    )
    with pytest.raises(InvalidCheck, match='valid (delivery|source) view index'):
        extract_probe_evidence(payload)
    with pytest.raises(InvalidCheck, match='valid (delivery|source) view index'):
        RouteProbes.assess(payload, Assessment(outcome='supported', view=1, reason='observed'))


@pytest.mark.parametrize('bad_entry,expected_msg', [
    (dict(index=12, effect=None, evidence='entered'), 'invalid or missing observation effect'),
    (dict(index=12, effect='bogus_effect', evidence='entered'), 'invalid or missing observation effect'),
    (dict(index=12, evidence='entered'), 'invalid or missing observation effect'),
    (dict(index=12, effect='crossed', evidence=None), 'invalid or missing observation evidence'),
])
def test_invalid_effect_or_evidence_observation_cannot_be_cited_in_schema_or_runtime(bad_entry, expected_msg):
    payload = dict(
        open_probe=dict(source=10, delivered=11, question='gate?'),
        probe_results=[bad_entry, dict(index=14, effect='view_only', evidence='turned toward doorway')],
    )
    evidence = extract_probe_evidence(payload)
    assert evidence.all_views == (14,)
    assert evidence.decisive_views == (14,)
    schema = CheckedCourse.model_json_schema()
    plan_schema_constraints(evidence, None)(schema)
    _assert_strict_provider_schema(schema)
    validator = Draft202012Validator(schema)

    for outcome in ('supported', 'contradicted', 'inconclusive', 'untested'):
        assert not validator.is_valid(_course_doc(dict(outcome=outcome, view=12, reason='observed')))
        with pytest.raises(InvalidCheck, match=expected_msg):
            RouteProbes.assess(payload, Assessment(outcome=outcome, view=12, reason='observed'))

    # Legitimate view_only observation with concrete evidence remains usable as a working hypothesis.
    assert validator.is_valid(_course_doc(dict(outcome='supported', view=14, reason='doorway visible')))
    checked = RouteProbes.assess(payload, Assessment(outcome='supported', view=14, reason='doorway visible'))
    assert checked['effect'] == 'view_only' and 'credited' not in checked


def test_duplicate_view_index_is_order_independent_and_rejected_by_schema_and_runtime():
    uncertain_12 = dict(index=12, effect='uncertain', evidence='fog')
    crossed_12 = dict(index=12, effect='crossed', evidence='entered')
    clean_14 = dict(index=14, effect='obstructed', evidence='iron bars')
    payload_a = dict(open_probe=dict(source=10, delivered=11, question='gate?'),
                     probe_results=[uncertain_12, crossed_12, clean_14])
    payload_b = dict(open_probe=dict(source=10, delivered=11, question='gate?'),
                     probe_results=[crossed_12, uncertain_12, clean_14])
    ev_a = extract_probe_evidence(payload_a)
    ev_b = extract_probe_evidence(payload_b)
    assert ev_a.all_views == ev_b.all_views == (14,)
    assert ev_a.decisive_views == ev_b.decisive_views == (14,)

    schema_a, schema_b = CheckedCourse.model_json_schema(), CheckedCourse.model_json_schema()
    plan_schema_constraints(ev_a, None)(schema_a)
    plan_schema_constraints(ev_b, None)(schema_b)
    assert schema_a == schema_b
    _assert_strict_provider_schema(schema_a)
    validator = Draft202012Validator(schema_a)

    for payload in (payload_a, payload_b):
        for outcome in ('supported', 'contradicted', 'inconclusive', 'untested'):
            assert not validator.is_valid(_course_doc(dict(outcome=outcome, view=12, reason='dup')))
            with pytest.raises(InvalidCheck, match='duplicate observations'):
                RouteProbes.assess(payload, Assessment(outcome=outcome, view=12, reason='dup'))
        assert validator.is_valid(_course_doc(dict(outcome='contradicted', view=14, reason='bars')))
        assert RouteProbes.assess(payload, Assessment(outcome='contradicted', view=14, reason='bars'))['view'] == 14


@pytest.mark.parametrize('probe_results', [
    [],
    [dict(index=12, effect='obstructed', evidence='   ')],
    [dict(index=12, effect='uncertain', evidence='blurred camera')],
    [
        dict(index=11, effect='crossed', evidence='at delivery must be ignored'),
        dict(index=12, effect='uncertain', evidence='foggy view'),
        dict(index=13, effect='obstructed', evidence='  '),
        dict(index=14, effect='obstructed', evidence='iron bars'),
        dict(index=16, effect='crossed', evidence='entered hall'),
    ],
])
@pytest.mark.parametrize('research_mode', [False, True])
def test_constrained_assessment_schema_matches_runtime_assess_exhaustively(probe_results, research_mode):
    payload = dict(
        open_probe=dict(source=10, delivered=11, question='Is the upper gate passable?'),
        probe_results=probe_results,
    )
    evidence = extract_probe_evidence(payload)
    questions = {1: 'upper gate hint', 3: 'lower tunnel hint'} if research_mode else None
    model = CheckedResearchCourse if research_mode else CheckedCourse
    schema = model.model_json_schema()
    constrain = plan_schema_constraints(evidence, questions)
    assert constrain is not None
    constrain(schema)
    _assert_strict_provider_schema(schema)
    validator = Draft202012Validator(schema)

    candidate_views = [None, 1, 10, 11, 12, 13, 14, 15, 16, 99]
    for outcome in ('supported', 'contradicted', 'inconclusive', 'untested'):
        for view in candidate_views:
            doc = _course_doc(
                dict(outcome=outcome, view=view, reason='observed state'),
                public_question=1 if research_mode else None,
                include_research=research_mode,
            )
            schema_ok = validator.is_valid(doc)
            try:
                RouteProbes.assess(payload, Assessment(outcome=outcome, view=view, reason='observed state'))
                runtime_ok = True
            except InvalidCheck:
                runtime_ok = False
            assert schema_ok is runtime_ok, f'mismatch for outcome={outcome}, view={view}, results={probe_results}'

    if research_mode:
        valid_check = dict(outcome='untested', view=None, reason='not attempted')
        assert validator.is_valid(_course_doc(valid_check, public_question=None, include_research=True))
        assert validator.is_valid(_course_doc(valid_check, public_question=1, include_research=True))
        assert validator.is_valid(_course_doc(valid_check, public_question=3, include_research=True))
        for bad_q in (0, 2, 99):
            assert not validator.is_valid(_course_doc(valid_check, public_question=bad_q, include_research=True))


def test_public_question_constraint_covers_research_course_and_empty_dict_safely():
    schema = ResearchCourse.model_json_schema()
    constrain_public_question_schema(schema, {2: 'topic a', 5: 'topic b'})
    _assert_strict_provider_schema(schema)
    validator = Draft202012Validator(schema)
    base = dict(status='uncertain', evidence='closed', objective='check route', verify='landmark')
    assert validator.is_valid(dict(base, public_question=None))
    assert validator.is_valid(dict(base, public_question=2))
    assert validator.is_valid(dict(base, public_question=5))
    assert not validator.is_valid(dict(base, public_question=0))
    assert not validator.is_valid(dict(base, public_question=3))

    empty_schema = ResearchCourse.model_json_schema()
    constrain_public_question_schema(empty_schema, {})
    _assert_strict_provider_schema(empty_schema)
    empty_validator = Draft202012Validator(empty_schema)
    assert empty_validator.is_valid(dict(base, public_question=None))
    assert not empty_validator.is_valid(dict(base, public_question=0))


def test_parallel_updates_cannot_mutate_inflight_payload_or_expand_citable_views():
    facts = MissionEvidence(None)
    facts.record(event(2), None)
    entered, release = Event(), Event()
    captured_schemas = []
    client = Planner()

    def answer(name, schema, *args, **kw):
        if schema is Course:
            return schema(status='uncertain', objective='check gate?', verify='see past gate', evidence='arch')
        assert schema is CheckedResearchCourse
        built = schema.model_json_schema()
        kw['constrain'](built)
        _assert_strict_provider_schema(built)
        captured_schemas.append((json.loads(kw['prompt_text']), built))
        entered.set()
        assert release.wait(2)
        # Cite view 5, which arrived in parallel AFTER this request was snapshotted.
        return schema(
            status='reorient', objective='try side alley', verify='open path', evidence='bars',
            public_question=0, check=dict(outcome='contradicted', view=5, reason='saw later view'),
        )

    client.structured_review = answer
    sent = []
    nav = Navigator(lambda: client, Event(), 'goal', Strategy(), questions=['guide'], research=sent.append)
    try:
        # Step 1 -> deliver uncertain probe at decision 2 (without research first by temporarily clearing)
        nav.questions.clear()
        nav.consult(1, [], [], facts=facts.snapshot())
        wait_for_reply(nav)
        assert nav.consult(2, [], [], facts=facts.snapshot())['state'] == 'probe_delivered'
        assert nav.probes.current['delivered'] == 2

        # Add one uncertain post-delivery observation (view 3) and a public question {0: 'guide'}.
        facts.record(event(3, effect='uncertain', evidence='occluded'), None)
        nav.questions = {0: 'guide'}
        nav.consult(4, [], [], facts=facts.snapshot())
        assert entered.wait(2)

        # Concurrently record a new decisive view 5 and mutate navigator questions & probes while _plan runs!
        facts.record(event(5, effect='obstructed', evidence='solid wall'), None)
        nav.questions[9] = 'later topic'
        nav.probes.current['question'] = 'mutated question'
        release.set()
        wait_for_reply(nav)

        # In-flight snapshot must remain frozen to view 3 (uncertain) and question {0}.
        body, schema = captured_schemas[0]
        assert [r['index'] for r in body['probe_results']] == [3]
        assert list(body['public_questions']) == ['0']
        validator = Draft202012Validator(schema)
        assert not validator.is_valid(_course_doc(
            dict(outcome='contradicted', view=5, reason='later'), public_question=0, include_research=True,
        ))
        assert not validator.is_valid(_course_doc(
            dict(outcome='contradicted', view=3, reason='uncertain view'), public_question=0, include_research=True,
        ))
        assert validator.is_valid(_course_doc(
            dict(outcome='inconclusive', view=3, reason='occluded'), public_question=0, include_research=True,
        ))
        assert not validator.is_valid(_course_doc(
            dict(outcome='untested', view=None, reason='none'), public_question=9, include_research=True,
        ))

        # Runtime strictly rejects citing view 5, preserves error, and never triggers research.
        assert nav.consult(6, [], [], facts=facts.snapshot()) is None
        assert not sent
        failed = nav.events[1]
        assert failed['state'] == 'failed' and failed['retryable'] is True
        assert 'unknown or pre-delivery' in failed['error']
    finally:
        release.set()
        nav.close()
