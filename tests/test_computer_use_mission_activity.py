from time import monotonic, sleep
from types import SimpleNamespace as NS

from src.computer_use.fast_actor import mission_activity as status


def test_lifecycle_and_disconnect(tmp_path, monkeypatch):
    read = lambda: status.read_activity(tmp_path)['sessions']
    assert not read()
    endpoint = NS(model='vision', provider='provider', effort='high', config={'key': 'secret'})
    writer = status.MissionActivity(tmp_path, 'run', 'expert', dict(director=endpoint, actor=endpoint),
                                    observe=False, web_search='enabled')
    try:
        writer.phase('running', number=2)
        writer.mark('director', 'working', 'thinking', frame=4)
        writer.dispatch(NS(actor='look', planner='plan', verifier='verify', review='learn',
                           evidence='visible'), NS(step='gate'), 1207)
        writer.mark('actor', 'ready', 'decision', 'turn', latency=402)
        writer.mark('research', 'ready', 'sources', 'result')
        writer.mark('actor', 'working', 'thinking', frame=7, log=False)
        deadline = monotonic()+4
        while monotonic() < deadline:
            rows = read()
            if rows and rows[0]['nodes']['actor']['frame'] == 7:
                break
            sleep(.02)
        snapshot, = rows
        assert snapshot['phase'] == 'running' and snapshot['round'] == 2
        assert snapshot['decisions'] == snapshot['searches'] == 1
        assert snapshot['nodes']['actor']['assignment'] == 'look'
        assert snapshot['nodes']['actor']['latency'] == 402
        assert snapshot['nodes']['observer']['state'] == 'off'
        assert snapshot['nodes']['director']['latency'] == 1207
        assert snapshot['objective'] == 'gate' and 'secret' not in str(snapshot)
        with monkeypatch.context() as patch:
            patch.setattr(status, 'SIGNAL_TIMEOUT_MS', -1)
            assert read()[0]['phase'] == 'disconnected'
    finally:
        writer.finish('stopped', 'cancelled')
    final, = read()
    assert final['ended'] and final['reason'] == 'cancelled'
    assert final['nodes']['actor']['state'] == 'stopped'
    assert final['events'][-1]['action'] == 'sources'


def test_concurrent_sessions_have_independent_events(tmp_path):
    def create(key):
        return status.MissionActivity(tmp_path, key, 'expert', dict(director=NS(
            provider='provider', model='lead', effort='high')), observe=True, web_search='disabled')
    a, b = create('a'), create('b')
    try:
        a.mark('director', 'working', 'recall')
        a.release_workers()
        for i in range(23):
            b.mark('observer', 'working', 'map', str(i))
    finally:
        a.finish('finished', 'goal_verified')
        b.finish('failed', 'stalled')
    result = {s['id']: s for s in status.read_activity(tmp_path)['sessions']}
    assert result['a']['nodes']['director']['action'] == 'cancelled'
    assert result['a']['phase'] == 'finished' and len(result['a']['events']) == 1
    assert len(result['b']['events']) == 16 and result['b']['events'][-1]['detail'] == '22'
