"""Boundary tests for parallel public reference research."""
import json
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace

import pytest

from src.computer_use.fast_actor import reference_search as rs
from src.computer_use.fast_actor.advice_contracts import Advice
from src.computer_use.fast_actor.advisory import ParallelAdvisor
from src.runtime_cancellation import CancellationRequested


def sse(*, repeat=False, url='https://example.org/guide', searched=True, status='completed'):
    citation = dict(type='url_citation', title='public guide', url=url)
    part = dict(type='output_text', text='a cited fact', annotations=[citation] if url else [])
    items = [dict(type='message', status='completed', role='assistant', content=[part])]
    if searched:
        items.insert(0, dict(type='web_search_call', status='completed'))
    response = dict(model='returned', reasoning={'effort': 'low'}, status=status, output=items if repeat else [],
                    usage=dict(input_tokens=9, output_tokens=3, total_tokens=12))
    events = [dict(type='response.output_item.done', item=i) for i in items]
    events.append(dict(type='response.completed', response=response))
    return '\n\n'.join('data: ' + json.dumps(e) for e in events)


@pytest.mark.parametrize('repeat', [False, True])
def test_items_counted_once(repeat):
    result = rs.parse_search(sse(repeat=repeat))
    assert result['model'] == 'returned' and result['effort'] == 'low'
    assert result['search_calls'] == 1 and result['tokens']['total_tokens'] == 12
    assert result['note'] == 'a cited fact'
    assert result['sources'] == [{'title': 'public guide', 'url': 'https://example.org/guide'}]


@pytest.mark.parametrize('body', [
    '', sse(url=''), sse(url='file:///secret'), sse(url='https://a:b@example.org'),
    sse(searched=False), sse(status='incomplete'), sse() + '\n' + sse(),
    'data: {"type":"response.failed"}',
])
def test_reject_incomplete_or_uncited_search(body):
    with pytest.raises(rs.SearchError):
        rs.parse_search(body)


def test_rejected_answer_is_metered_but_never_used_as_evidence():
    client = SimpleNamespace(close=lambda: None)
    owner = ParallelAdvisor(client, share_image=True, reference_notes='confirmed')
    owner.start_research(lambda **_: rs.parse_search(sse(url='')), cancel=Event())
    await_state(lambda: owner._research['status'] != 'running')
    data = owner.close()['research']
    assert data['status'] == 'failed' and 'URL citations' in data['error']
    assert data['tokens'] == dict(input_tokens=9, output_tokens=3, total_tokens=12)
    assert 'note' not in data and owner.reference_notes == 'confirmed'


def test_only_public_text_sent_and_http_error_redacted(monkeypatch):
    config = dict(model='owner-model', reasoningEffort='low', history=['private conversation'], timeoutMs=120000)
    credentials = SimpleNamespace(base_url='https://example.org/v1', headers={'Authorization': 'Bearer secret-value'})
    monkeypatch.setattr(rs, 'resolve_provider_request_credentials', lambda cfg: credentials)
    calls = []

    def send(transport, **kwargs):
        calls.append(kwargs)
        if len(calls) > 1:
            return SimpleNamespace(status_code=400, body='{"error":{"message":"unsupported secret-value"}}')
        return SimpleNamespace(status_code=200, body=sse())

    monkeypatch.setattr(rs.CurlHttpTransport, 'request', send)
    cancel = Event()
    kwargs = dict(provider_id='test', provider_config=config, query='public question', cancel=cancel)
    assert rs.search_public_references(**kwargs)['search_calls'] == 1
    payload = json.loads(calls[0]['body'])
    assert payload['model'] == 'owner-model' and payload['reasoning']['effort'] == 'low'
    assert payload['input'] == [dict(type='message', role='user',
                                     content=[dict(type='input_text', text='public question')])]
    assert payload['tools'] == [dict(type='web_search')] and payload['store'] is False
    assert calls[0]['cancel_event'] is cancel and not calls[0]['follow_redirects']
    assert calls[0]['timeout_sec'] == 120
    assert 'private conversation' not in json.dumps(payload)
    with pytest.raises(rs.SearchError, match='HTTP 400 unsupported') as exc:
        rs.search_public_references(**kwargs)
    assert 'secret-value' not in str(exc.value)
    config['apiStyle'] = 'chat'
    with pytest.raises(rs.SearchError, match='Responses'):
        rs.search_public_references(**kwargs)
    cancel.set()
    with pytest.raises(CancellationRequested):
        rs.search_public_references(**kwargs)
    assert len(calls) == 2


def await_state(condition):
    deadline = monotonic() + 2
    while not condition() and monotonic() < deadline:
        sleep(.002)
    assert condition()


@pytest.mark.parametrize('mode', ['ready', 'override', 'stop', 'error', 'cancel'])
def test_concurrent_search_is_read_only_and_respects_newer_references(mode):
    gate, running, cancel, stopped = Event(), Event(), Event(), Event()
    reviews = []

    def fetch(*, cancel):
        running.set()
        assert gate.wait(3)
        if cancel.is_set():
            stopped.set()
        if mode == 'error':
            raise RuntimeError('must not leak provider internals')
        return rs.parse_search(sse())

    def advise(**kwargs):
        reviews.append(json.loads(kwargs['prompt_text']))
        return Advice(note='check evidence')

    client = SimpleNamespace(advise=advise, close=lambda: None)
    owner = ParallelAdvisor(client, share_image=True, reference_notes='from owner')
    owner.start_research(fetch, cancel=cancel)
    assert running.wait(2)
    with pytest.raises(RuntimeError):
        owner.start_research(fetch, cancel=cancel)
    args = dict(scope=(1,), goal='private goal', steering=[], trace=[], images=[('frame', 'image/jpeg', 'private')],
                cancel=cancel)
    assert owner.consult(**args) == ''
    await_state(lambda: not owner._active)
    assert reviews[0]['reference_notes'] == 'from owner'
    if mode == 'stop':
        assert owner.close()['research']['status'] == 'cancelled'
        gate.set()
        assert stopped.wait(2)
        return
    if mode == 'override':
        assert owner.replace_references('newer') == 2
    if mode == 'cancel':
        cancel.set()
    gate.set()
    await_state(lambda: owner._research['status'] != 'running')
    if mode == 'ready':
        assert owner.consult(**args) == ''
        await_state(lambda: not owner._active)
        assert reviews[-1]['reference_notes'] == 'from owner\na cited fact'
        assert owner.consult(**args).endswith('"check evidence"')
    data = owner.close()['research']
    if mode == 'override':
        assert data['status'] == 'superseded' and owner.reference_notes == 'newer'
    elif mode == 'error':
        assert data['status'] == 'failed' and data['error'] == 'RuntimeError'
    elif mode == 'cancel':
        assert data['status'] == 'cancelled' and owner.reference_notes == 'from owner'
    else:
        assert data['applied_revision'] == 2 and data['ready_at'] == 1
