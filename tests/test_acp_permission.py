import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import HTTPException

from src import user_interaction_store as store
from src.harness.acp_permission import NodePermission, permission_outcome
from src.harness.acp_targets import TARGETS
from src.web_backend.user_interaction_api import UserInteractionApiDomain


OPTIONS = [{'kind': k, 'optionId': f'id-{i}'} for i, k in enumerate(
    ('allow_always', 'reject_once', 'allow_once', 'reject_always'))]
CALL = {'toolCallId': 'read', 'title': 'List files'}


@pytest.mark.parametrize('status,expected', [('submitted', 'id-2'), ('cancelled', 'id-1')])
def test_decision_from_node_form_is_one_shot(tmp_path, monkeypatch, status, expected):
    monkeypatch.setattr(store, 'get_memories_root', lambda: tmp_path)
    req = SimpleNamespace(acp_config=('antigravity', {}), cwd=str(tmp_path), graph_id='g',
                          node_instance_id='n', cancel_source=None)
    seen = []

    def emit(event):
        notice = json.loads(event['message'])
        assert not notice['description']
        if event['stage'] == 'user_interaction_created':
            item = store.read_interaction_request(notice['request_id'])
            assert 'Get-ChildItem' in item['schema']['description'] and str(tmp_path) in item['schema']['description']
            assert item['schema']['fields'] == [] and item['agent']['node_id'] == 'n'
            store.submit_interaction_response(item['id'], {}, status)
            seen.append(item['id'])
        else:
            assert event['stage'] == 'user_interaction_' + status

    handler = NodePermission(req, SimpleNamespace(emit=emit, started={'read'}, tools={
        'read': {'name': 'shell', 'arguments': 'Get-ChildItem'}}), lambda: True)
    for _ in range(2):
        assert permission_outcome({'toolCall': CALL, 'options': OPTIONS}, lambda c: handler(c, lambda: False)) == {
            'outcome': 'selected', 'optionId': expected}
    assert len(set(seen)) == 2


def test_no_permanent_grants_or_ambiguous_decisions():
    assert permission_outcome({'toolCall': CALL, 'options': OPTIONS[:1]}, Mock(side_effect=AssertionError)) == {
        'outcome': 'cancelled'}
    with pytest.raises(ValueError):
        permission_outcome({'toolCall': CALL, 'options': OPTIONS + [OPTIONS[2]]}, Mock(side_effect=AssertionError))
    assert permission_outcome({'toolCall': CALL, 'options': OPTIONS[2:]}, lambda _: 'reject_once') == {
        'outcome': 'cancelled'}


@pytest.mark.parametrize('stop', ['timeout', 'exited', 'interrupt'])
def test_pending_request_fails_closed(tmp_path, monkeypatch, stop):
    monkeypatch.setattr(store, 'get_memories_root', lambda: tmp_path)
    req = SimpleNamespace(acp_config=('antigravity', {}), cwd=str(tmp_path), graph_id='g',
                          node_instance_id='n', cancel_source=None)
    handler = NodePermission(req, SimpleNamespace(started=set(), emit=lambda _: None), lambda: stop != 'exited')
    handler.timeout = 1
    if stop == 'exited':
        with pytest.raises(RuntimeError, match='exited'):
            handler(CALL, lambda: False)
    else:
        assert handler(CALL, lambda: stop == 'interrupt') is None
    item, = store.list_interaction_requests('all')
    assert item['status'] == ('expired' if stop == 'timeout' else 'cancelled')
    with pytest.raises(ValueError, match='already'):
        store.submit_interaction_response(item['id'], {})


def test_native_launch_requires_explicit_opt_in():
    target = TARGETS['antigravity']
    assert '--dangerously-skip-permissions' not in target.launch_args('interactive')
    assert target.launch_args('yolo') == (*target.args, '--dangerously-skip-permissions')
    with pytest.raises(ValueError):
        target.launch_args('auto')


def test_permission_request_restricted_to_developer(tmp_path, monkeypatch):
    monkeypatch.setattr(store, 'get_memories_root', lambda: tmp_path)
    item = store.create_node_interaction(schema={'kind': 'acp_permission'}, timeout_sec=60,
                                         graph_id='g', node_id='n', node_name='n')
    core = Mock()
    core.access_api.require_developer.side_effect = HTTPException(403, 'developer required')
    api = UserInteractionApiDomain(core)
    assert api.list_user_interactions(request=Mock()) == {'requests': []}
    with pytest.raises(HTTPException) as err:
        api.submit_user_interaction(item['id'], {}, request=Mock())
    assert err.value.status_code == 403 and store.read_interaction_request(item['id'])['status'] == 'pending'


@pytest.mark.parametrize('selected_option_id', ['id-0', 'id-1', 'id-2', 'id-3'])
def test_permission_supports_all_four_acp_option_kinds(tmp_path, monkeypatch, selected_option_id):
    monkeypatch.setattr(store, 'get_memories_root', lambda: tmp_path)
    req = SimpleNamespace(acp_config=('antigravity', {}), cwd=str(tmp_path), graph_id='g',
                          node_instance_id='n', cancel_source=None)

    def emit(event):
        if event['stage'] != 'user_interaction_created':
            return
        notice = json.loads(event['message'])
        item = store.read_interaction_request(notice['request_id'])
        decision_field = item['schema']['fields'][0]
        assert decision_field['id'] == 'decision' and decision_field['type'] == 'select'
        assert {opt['value'] for opt in decision_field['options']} == {'id-0', 'id-1', 'id-2', 'id-3'}
        store.submit_interaction_response(
            item['id'],
            {'values': {'decision': selected_option_id}, 'files': {}},
            'submitted',
        )

    handler = NodePermission(req, SimpleNamespace(emit=emit, started=set(), tools={}), lambda: True)
    outcome = permission_outcome(
        {'toolCall': CALL, 'options': OPTIONS},
        lambda c, offered: handler(c, lambda: False, offered),
    )
    assert outcome == {'outcome': 'selected', 'optionId': selected_option_id}
