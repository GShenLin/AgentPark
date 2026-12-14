from types import SimpleNamespace

import pytest

from src.computer_use import windows_uia as uia
from src.computer_use.contracts import ComputerUseError, PatternUnavailable


class Client:
    def __init__(self):
        self.focus = 'edit'
        self.records = {
            name: dict(index=index, runtime_id=[42, index], name=name, control_type=kind,
                       automation_id='', rect=[0, 0, 100, 20], enabled=True, visible=True, password=False)
            for index, (name, kind) in enumerate([('root', 'Window'), ('edit', 'Edit')])
        }

    def window(self, _hwnd): return 'root'
    def focused(self): return self.focus
    def runtime_id(self, element): return self.records[element]['runtime_id']
    def record(self, element, index): return {**self.records[element], 'index': index}
    def children(self, element): return ['edit'] if element == 'root' else []
    def value(self, element, limit): return 'content'[:limit]
    def text(self, element): return {'document_text': 'content', 'selected_text': 'tent'}


def test_observation_keeps_tree_focus_and_selected_text_contract():
    result = uia._observe(Client(), 1, True, 100, None)
    assert result['focus'] == [42, 1]
    assert result['elements'][1]['value'] == 'content'
    assert result['accessibility']['selected_text'] == 'tent'
    assert result['accessibility']['focused_element'] == result['elements'][1]
    assert result['accessibility']['truncated'] is False


def test_missing_runtime_identity_is_never_used_to_match_focus_or_actions():
    client = Client()
    for record in client.records.values(): record['runtime_id'] = None
    result = uia._observe(client, 1, True, 100, None)
    assert result['accessibility']['focused_element'] is None
    with pytest.raises(ComputerUseError, match='no longer present'):
        uia._resolve_element(client, 1, client.records['edit'])


def test_unsupported_pattern_is_explicit_and_other_errors_propagate():
    client = Client()
    def unsupported(*args): raise PatternUnavailable('Value')
    client.value = unsupported
    assert uia._observe(client, 1, True, 100, None)['elements'][1]['value_pattern_supported'] is False
    def broken(*args): raise RuntimeError('provider disconnected')
    client.value = broken
    with pytest.raises(RuntimeError, match='provider disconnected'):
        uia._observe(client, 1, True, 100, None)


@pytest.mark.parametrize('change,message', [
    ({'password': True}, 'Password'), ({'enabled': False}, 'visible and enabled'),
    ({'visible': False}, 'visible and enabled'), ({'rect': [1, 0, 100, 20]}, 'moved'),
    ({'runtime_id': [42, 9]}, 'no longer present'),
])
def test_stale_or_protected_controls_rejected_before_guard_and_action(monkeypatch, change, message):
    client = Client()
    observed = dict(client.records['edit'])
    client.records['edit'].update(change)
    monkeypatch.setattr(uia, '_get_runtime', lambda: SimpleNamespace(call=lambda fn: fn(client)))
    with pytest.raises(ComputerUseError, match=message):
        uia.element_action(1, observed, 'set_value', {'value': 'test'}, None,
                           lambda: pytest.fail('guard reached for invalid target'))


def test_guard_runs_before_native_action(monkeypatch):
    client = Client()
    events = []
    client.set_value = lambda element, value: events.append((element, value))
    monkeypatch.setattr(uia, '_get_runtime', lambda: SimpleNamespace(call=lambda fn: fn(client)))
    uia.element_action(1, client.records['edit'], 'set_value', {'value': 'test'}, None,
                       lambda: events.append('guard'))
    assert events == ['guard', ('edit', 'test')]
