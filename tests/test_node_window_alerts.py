import threading
import time

from src.web_backend.graph_event_stream import GraphEventStreamStore
from src.web_backend.node_window_alerts import NodeWindowAlerts


def event(receipt='done', session_id='default', node_id='Agent'):
    return {'event': 'work_persisted_alert', 'alert_id': receipt, 'node_instance_id': node_id, 'session_id': session_id}


def wait_for(predicate):
    deadline = time.monotonic() + 3
    while not predicate():
        assert time.monotonic() < deadline, 'Background delivery did not finish'
        time.sleep(0.01)


def test_completion_opens_with_no_browser_or_frontend_subscribers():
    events, calls = GraphEventStreamStore(), []
    service = NodeWindowAlerts(events, lambda *target: calls.append(target))
    service.start(9876)
    try:
        events.publish('g', event(session_id='a' * 32))
        wait_for(lambda: service.status()['last_delivery'] is not None)
        assert calls == [('Agent', 'g', 9876, 'a' * 32)]
        assert service.status()['last_delivery']['session_id'] == 'a' * 32
        assert service.status()['last_delivery']['outcome'] == 'opened'
    finally:
        service.close()


def test_only_the_viewed_node_in_the_same_graph_is_suppressed():
    events, calls = GraphEventStreamStore(), []
    service = NodeWindowAlerts(events, lambda *target: calls.append(target))
    service.start(9876)
    try:
        service.set_viewing('tab-a', ('g', 'Agent'))
        service.set_viewing('tab-b', ('g', 'Agent'))
        service.set_viewing('tab-a', None)
        events.publish('g', event('visible', session_id='a' * 32))
        assert service.status()['last_delivery']['outcome'] == 'foreground'
        assert service.status()['last_delivery']['viewing_at_decision'] == (('g', 'Agent'),)
        assert not calls

        events.publish('g', event('other-node', node_id='Other'))
        events.publish('another-graph', event('other-graph'))
        wait_for(lambda: service.status()['last_delivery']['alert_id'] == 'other-graph')
        assert service.status()['last_delivery']['viewing_at_decision'] == (('g', 'Agent'),)
        assert calls == [('Other', 'g', 9876, 'default'), ('Agent', 'another-graph', 9876, 'default')]

        service.set_viewing('tab-b', ('g', 'Other'))
        events.publish('g', event('switched', node_id='Other'))
        assert service.status()['last_delivery']['outcome'] == 'foreground'
        events.publish('g', event('closed'))
        wait_for(lambda: service.status()['last_delivery']['alert_id'] == 'closed')
        service.set_viewing('tab-b', None)
        events.publish('g', event('visible'))  # Suppressed events do not reopen later.
        events.publish('g', event('closed'))
        events.publish('g', event('after-close'))
        wait_for(lambda: service.status()['last_delivery']['alert_id'] == 'after-close')
        assert calls == [('Other', 'g', 9876, 'default'), ('Agent', 'another-graph', 9876, 'default'),
                         ('Agent', 'g', 9876, 'default'), ('Agent', 'g', 9876, 'default')]
    finally:
        service.close()


def test_queued_deliveries_recheck_the_viewed_node_before_launching():
    events, calls = GraphEventStreamStore(), []
    release, started = threading.Event(), threading.Event()

    def launch(node_id, _graph_id, _port, _session_id):
        if node_id == 'First':
            started.set()
            assert release.wait(3)
        calls.append(node_id)

    service = NodeWindowAlerts(events, launch)
    service.start(9876)
    try:
        events.publish('g', event('first', node_id='First'))
        assert started.wait(1)
        events.publish('g', event('other', node_id='Other'))
        events.publish('g', event('viewed'))
        service.set_viewing('tab', ('g', 'Agent'))
        release.set()
        wait_for(lambda: service.status()['last_delivery'] is not None
                 and service.status()['last_delivery']['alert_id'] == 'viewed')
        assert service.status()['last_delivery']['outcome'] == 'foreground'
        assert calls == ['First', 'Other']
    finally:
        release.set()
        service.close()


def test_slow_launch_does_not_block_execution_or_lose_burst_completions():
    events, calls = GraphEventStreamStore(history_limit=1), []
    release, started = threading.Event(), threading.Event()

    def launch(*target):
        started.set()
        assert release.wait(3)
        calls.append(target)

    service = NodeWindowAlerts(events, launch)
    service.start(9876)
    try:
        events.publish('g', event('first'))
        assert started.wait(1)
        for i in range(30):
            events.publish('g', event(str(i)))
            events.publish('g', {'event': 'node_output'})
        release.set()
        wait_for(lambda: len(calls) == 31)
    finally:
        release.set()
        service.close()


def test_failures_are_reported_and_do_not_disable_later_delivery(caplog):
    events = GraphEventStreamStore()

    def launch(*_target):
        raise RuntimeError('renderer failed')

    service = NodeWindowAlerts(events, launch)
    service.start(9876)
    try:
        events.publish('g', event())
        wait_for(lambda: events.get('g')['event'] == 'node_window_alert_failed')
        assert service.status()['last_delivery']['error'] == 'renderer failed'
        assert 'Node window alert failed' in caplog.text
        service.launch = lambda *_target: None
        events.publish('g', event('next'))
        wait_for(lambda: service.status()['last_delivery']['outcome'] == 'opened')
    finally:
        service.close()


def test_snapshots_progress_and_shutdown_do_not_launch_windows():
    events, calls = GraphEventStreamStore(), []
    service = NodeWindowAlerts(events, lambda *target: calls.append(target))
    service.start(9876)
    events.publish('g', {**event(), 'stream_snapshot': True})
    events.publish('g', {'event': 'node_output'})
    service.close()
    events.publish('g', event())
    assert not calls
    assert not service.status()['running']


def test_disabled_completion_popups_suppress_window_launch_and_reject_non_boolean(caplog):
    events, calls = GraphEventStreamStore(), []
    service = NodeWindowAlerts(events, lambda *target: calls.append(target))
    service.start(9876)
    try:
        events.publish('g', {**event('disabled-1'), 'completion_popup_enabled': False})
        assert service.status()['last_delivery']['outcome'] == 'disabled'
        assert not calls

        events.publish('g', {**event('invalid-1'), 'completion_popup_enabled': 'false'})
        assert 'invalid completion_popup_enabled' in caplog.text
        assert not calls

        events.publish('g', {**event('enabled-1'), 'completion_popup_enabled': True})
        wait_for(lambda: service.status()['last_delivery']['alert_id'] == 'enabled-1')
        assert service.status()['last_delivery']['outcome'] == 'opened'
        assert calls == [('Agent', 'g', 9876, 'default')]
    finally:
        service.close()
