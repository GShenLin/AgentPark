"""One process-wide launch gate. Every discrete loss keeps an independent training example."""
from __future__ import annotations

from collections import deque
import json
import os
from pathlib import Path
import subprocess
import sys
from uuid import uuid4
from threading import Condition, Lock, Thread
from time import monotonic, sleep

from pydantic import TypeAdapter

from ...realtime.phase_match import Study
from ...realtime.impact import ImpactEvidence

_WORKER = Path(__file__).resolve().parents[2]/'realtime'/'replay_kernel.py'
_STUDIES = TypeAdapter(list[Study])


class LaunchGate:
    def __init__(self):
        self.lock = Lock()
        self.next_launch = 0.

    def start(self):
        with self.lock:
            while (delay := self.next_launch-monotonic()) > 0:
                sleep(delay)
            flags = subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS if os.name == 'nt' else 0
            child = subprocess.Popen([sys.executable, '-I', str(_WORKER)], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=flags,
                                     env=dict(os.environ, OPENBLAS_NUM_THREADS='1', OMP_NUM_THREADS='1',
                                              MKL_NUM_THREADS='1'))
            started = monotonic()
            self.next_launch = started+1.
            return child, started


_GATE = LaunchGate()


class DamageReplay:
    """Queue immutable references only on the perception thread. All IPC is off the input path."""
    def __init__(self):
        self.condition = Condition()
        self.pending = deque()
        self.closed = False
        self.thread = None
        self.results = []
        self.persist = None
        self.tasks = {}
        self.jobs = []
        self.accepted = set()
        self.declines = 0

    def submit(self, loss, samples, segment, *, intervention=None):
        if loss.decline_from is not None:
            self.declines += 1
            return
        with self.condition:
            if self.closed or loss.frame in self.accepted:
                return
            self.accepted.add(loss.frame)
            # No JPEG or desktop data leaves the recorder. Keep independent cuts in a burst.
            frames = [(s.ms, s.frame, s.subjects) for s in samples
                      if s.segment == segment and loss.at_ms-2300 <= s.ms < loss.at_ms]
            evidence = intervention or ImpactEvidence(key=uuid4().hex, response=None, before=loss.before,
                                                       after=loss.after, reaction_ms=0)
            self.tasks[loss.frame] = dict(key=evidence.key, at_ms=loss.at_ms, status='queued')
            self.pending.append((loss, frames, evidence))
            if self.thread is None:
                self.thread = Thread(target=self._run, daemon=True, name='damage-replay-dispatch')
                self.thread.start()
            self.condition.notify()

    def _run(self):
        while True:
            with self.condition:
                self.condition.wait_for(lambda: self.pending or self.closed)
                if not self.pending:
                    return
            child = None
            job = dict(status='starting')
            batch = []
            try:
                child, started = _GATE.start()
                with self.condition:
                    batch = list(self.pending)
                    self.pending.clear()
                    for loss, _, _ in batch:
                        self.tasks[loss.frame].update(status='processing', pid=child.pid)
                job.update(pid=child.pid, launched_ms=round(started*1000), status='processing')
                data = [dict(frame=loss.frame, at_ms=loss.at_ms, intervention=evidence.model_dump(),
                             samples=[[ms, frame, [[s.number, s.views.hex()] for s in subjects]]
                                      for ms, frame, subjects in frames]) for loss, frames, evidence in batch]
                stdout, stderr = child.communicate(json.dumps(data).encode('ascii'), timeout=8*len(batch))
                if child.returncode:
                    raise RuntimeError(f'Replay worker exited {child.returncode}: '
                                       + stderr.decode('utf8', 'replace')[-260:])
                rows = _STUDIES.validate_json(stdout, strict=True)
                if ([(s.frame, s.at_ms, s.timing.evidence if s.timing else None) for s in rows]
                        != [(e.frame, e.at_ms, evidence) for e, _, evidence in batch]):
                    raise ValueError('Replay did not preserve contact identities.')
                stored = self.persist(rows) if self.persist else False
                with self.condition:
                    self.results.extend(rows)
                    for row in rows:
                        self.tasks[row.frame].update(status='learned', durable=stored,
                            finding=row.timing.finding, next_test=row.timing.next_test,
                            target_lead_ms=row.timing.target_lead_ms)
                job.update(status='learned', elapsed_ms=round((monotonic()-started)*1000),
                           studies=[r.summary() for r in rows])
            except Exception as exc:
                if not batch:
                    with self.condition:
                        batch = list(self.pending)
                        self.pending.clear()
                job.update(status='failed', error=f'{type(exc).__name__}: {exc}'[:360])
            finally:
                if child is not None and child.poll() is None:
                    child.kill()
                    child.communicate()
                with self.condition:
                    job['frames'] = [e.frame for e, _, _ in batch]
                    if job['status'] == 'failed':
                        for frame in job['frames']:
                            self.tasks[frame].update(status='failed', error=job['error'])
                    self.jobs.append(job)
                    self.condition.notify_all()

    def snapshot(self):
        with self.condition:
            return tuple(self.results)

    def finish(self):
        with self.condition:
            self.closed = True
            self.condition.notify_all()
        if self.thread:
            self.thread.join()

    def stats(self):
        with self.condition:
            return dict(accepted=len(self.accepted), cumulative_declines=self.declines,
                        completed=len(self.results), jobs=list(self.jobs),
                        tasks=[dict(row, frame=frame) for frame, row in self.tasks.items()])
