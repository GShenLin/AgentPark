"""Cross-process status for the owner console. Never stores frames, credentials or tool arguments."""
from __future__ import annotations

from collections import deque
from contextlib import closing
import json
import logging
from pathlib import Path
import sqlite3
from threading import Event, Lock, Thread
from time import time_ns, sleep


def now():
    return time_ns() // 1_000_000


HEARTBEAT_SEC = 2
SIGNAL_TIMEOUT_MS = 6 * HEARTBEAT_SEC * 1000
DB = 'mission-activity.sqlite3'
ROLES = ('director', 'observer', 'research', 'planner', 'actor', 'verifier', 'review')


def read_activity(root: Path):
    path = root / DB
    if not path.is_file():
        return dict(now=now(), sessions=[])
    with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True)) as conn:
        rows = conn.execute('SELECT updated, snapshot FROM activity ORDER BY updated DESC').fetchall()
    clock = now()
    sessions = []
    for updated, raw in rows:
        snapshot = json.loads(raw)
        if not snapshot['ended'] and clock - updated > SIGNAL_TIMEOUT_MS:
            snapshot['phase'] = 'disconnected'
        sessions.append(dict(snapshot, updated=updated))
    return dict(now=clock, sessions=sessions)


class MissionActivity:
    """Coalesce updates off the input thread. Only this writer owns a run's lifecycle."""

    def __init__(self, root, run_id, profile, endpoints, *, observe, web_search):
        self.path = root / DB
        self.lock = Lock()
        self.dirty = Event()
        self.ended = False
        self.events = deque(maxlen=16)
        self.nodes = {}
        self.state = dict(id=run_id, profile=profile, started=now(), phase='starting', round=1,
                          ended=False, objective='', evidence='', reason='', decisions=0, searches=0)
        for role in ROLES:
            endpoint = endpoints.get(role)
            model = endpoint.model if endpoint else ''
            enabled = bool(endpoint)
            if role == 'observer':
                enabled, model = observe, 'OneVision 2.5 · 4B'
            if role == 'research' and not enabled:
                enabled = web_search == 'enabled'
                model = endpoints['director'].model
            self.nodes[role] = dict(model=model, state='waiting' if enabled else 'off',
                                    action='', detail='', assignment='', since=now(), latency=None, frame=None)
        self.state.update(provider=endpoints['director'].provider,
                          effort=endpoints['director'].effort, web=web_search)
        root.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('''CREATE TABLE IF NOT EXISTS activity (
                id TEXT PRIMARY KEY, updated INTEGER NOT NULL, snapshot TEXT NOT NULL)''')
            # The console keeps the latest completed run and concurrent live sessions.
            db.execute('DELETE FROM activity WHERE updated < ?', (now()-SIGNAL_TIMEOUT_MS,))
        self.thread = Thread(target=self._publish, name='mission-status', daemon=True)
        self.thread.start()

    def mark(self, role, state, action, detail='', *, frame=None, latency=None, log=True):
        with self.lock:
            if self.ended:
                return
            at = now()
            node = self.nodes[role]
            if (node['action'], node['state']) != (action, state):
                node['since'] = at
            if detail:
                node['detail'] = detail[:360]
            if latency is not None:
                node['latency'] = latency
            if frame is not None:
                node['frame'] = frame
            node.update(state=state, action=action)
            if action == 'decision':
                self.state['decisions'] += 1
            if action == 'sources':
                self.state['searches'] += 1
            if log:
                self.events.append(dict(at=at, role=role, action=action, detail=detail[:180]))
        self.dirty.set()

    def phase(self, phase, *, number=None, reason=''):
        with self.lock:
            self.state.update(phase=phase, reason=reason)
            if number is not None:
                self.state['round'] = number
        self.dirty.set()

    def dispatch(self, plan, objective, latency):
        with self.lock:
            for role in ('actor', 'planner', 'verifier', 'review'):
                self.nodes[role]['assignment'] = getattr(plan, role)
            self.state.update(evidence=plan.evidence, objective=objective.step if objective else '')
        self.mark('director', 'ready', 'assigned', plan.actor, latency=latency)

    def release_workers(self):
        """A cancelled asynchronous worker may exit before publishing its final result."""
        with self.lock:
            for role in ('director', 'planner', 'research', 'verifier', 'observer'):
                node = self.nodes[role]
                if node['state'] == 'working':
                    node.update(state='waiting', action='cancelled', since=now())
        self.dirty.set()

    def _publish(self):
        try:
            with closing(sqlite3.connect(self.path)) as db:
                while True:
                    self.dirty.clear()
                    with self.lock:
                        snapshot = dict(self.state, nodes={k:dict(v) for k,v in self.nodes.items()},
                                        events=list(self.events))
                    with db:
                        db.execute('INSERT OR REPLACE INTO activity VALUES (?, ?, ?)',
                                   (snapshot['id'], now(), json.dumps(snapshot, ensure_ascii=False)))
                    if snapshot['ended']:
                        return
                    self.dirty.wait(HEARTBEAT_SEC)
                    if self.dirty.is_set():
                        # Bound writer activity during concurrent decisions without delaying controls.
                        sleep(.12)
        except Exception:
            logging.getLogger(__name__).exception('Cannot publish Computer Use mission activity')

    def finish(self, phase, reason):
        with self.lock:
            self.ended = True
            self.state.update(phase=phase, ended=True, reason=reason)
            for node in self.nodes.values():
                if node['state'] == 'working':
                    node['state'] = 'stopped'
        self.dirty.set()
        self.thread.join()
