"""Latest-frame observer. A prediction describes only its source frame and carries no authority."""
from __future__ import annotations

from collections import deque
import json
import os
from pathlib import Path
import struct
import subprocess
from threading import Event, Lock, Thread
from time import monotonic

from ..contracts import ComputerUseError


SCENES = dict(A='other_gameplay', B='floor_view', C='map', D='menu_or_unclear')


def scene_context(director, episode):
    if episode is None:
        return ''
    if director.scene_observer is None:
        folder = director.folder/director.run_id/str(director.index+1)
        director.scene_observer = SceneObserver(folder, episode.frames, episode.edges, director.activity)
    director.scene_observer.check()
    events = director.scene_observer.history.snapshot()
    if not events:
        return ''
    return ('\nOV2.5 historical scene estimates in source time. Verify against current image before acting. '
            'If the same view persists after attempted movement, check camera and ground continuity. '
            'If maps keep recurring without displacement, test a different exit before reopening. '
            + json.dumps(events[-5:], separators=(',', ':')))


class SceneHistory:
    def __init__(self):
        self.lock = Lock()
        self.events = deque(maxlen=16)
        self.samples = deque(maxlen=16)

    def add(self, frame, ms, label, jpeg=None, release=None):
        scene = SCENES[label]
        with self.lock:
            changed = bool(self.events and self.events[-1]['scene'] != scene)
            if jpeg and (changed or release is not None):
                self.samples.append(((frame, ms, jpeg), changed, release))
            if self.events and not changed:
                self.events[-1].update(last_frame=frame, last_ms=ms, samples=self.events[-1]['samples']+1)
            else:
                self.events.append(dict(scene=scene, first_frame=frame, first_ms=ms,
                                        last_frame=frame, last_ms=ms, samples=1))
            return self.events[-1]['samples'] == 1

    def snapshot(self):
        with self.lock:
            return [dict(row) for row in self.events]

    def interleave(self, decisions, limit):
        """Retain the endpoints and most recent decision pair. Never add a future observation."""
        if len(decisions) < 2 or limit <= 3:
            return decisions, []
        first, last = decisions[0], decisions[-1]
        known = {s[0] for s in decisions}
        with self.lock:
            candidates = [(s, change, release) for s, change, release in reversed(self.samples)
                          if first[0] < s[0] < last[0] and first[1] < s[1] < last[1] and s[0] not in known]
        extra = []
        notes = []
        for s, change, release in candidates:
            before = max(d[1] for d in decisions if d[1] < s[1])
            if release is not None and release[0] < before:
                release = None
            if not change and release is None:
                continue
            extra.append(s)
            notes.append(dict(frame=s[0], scene_transition=change, preceding_release_ms_key=release))
            if len(extra) >= min(2, limit-3):
                break
        keep = limit-len(extra)-1
        return sorted([first, *decisions[1:][-keep:], *extra], key=lambda s: s[0]), notes[::-1]


def record_scene(folder, history, log, sample, label, release, latency_ms):
    """Publish immutable transition images before the log entry that references them."""
    entry = dict(frame=sample.frame, ms=sample.ms, scene=SCENES[label], latency_ms=latency_ms)
    if history.add(sample.frame, sample.ms, label, sample.jpeg, release):
        name = f'ov25-{sample.frame}-{sample.ms}.jpg'
        path = folder/name
        with path.open('xb') as output:
            output.write(sample.jpeg)
        entry['image'] = name
    print(json.dumps(entry), file=log, flush=True)


class SceneObserver:
    def __init__(self, folder: Path, frames, edges, activity):
        self.activity = activity
        if activity:
            activity.mark('observer', 'working', 'loading')
        home = Path(os.environ.get('AGENTPARK_OV25_HOME', Path.home()/'.agentpark'/'models'/'ov25'))
        python = home/'.venv'/('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
        model = home/'model'
        if not python.is_file() or not (model/'config.json').is_file():
            raise ComputerUseError(f'OV2.5 installation incomplete in {home}')
        folder.mkdir(parents=True, exist_ok=True)
        self.log = folder/'ov25.jsonl'
        self.stderr = folder/'ov25.stderr'
        self.history = SceneHistory()
        self.stop = Event()
        self.error = None
        with self.stderr.open('ab') as err:
            self.process = subprocess.Popen(
                [str(python), '-I', str(Path(__file__).with_name('ov25_worker.py')), str(model)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        self.thread = Thread(target=self._run, args=(frames, edges), daemon=True, name='OV25-observer')
        self.thread.start()

    def _run(self, frames, edges):
        proc = self.process
        try:
            if proc.stdout.readline().strip() != b'ready':
                raise RuntimeError(f'OV2.5 failed startup, see {self.stderr}')
            last = None
            last_ms = -1
            with self.log.open('a', encoding='utf8') as log:
                while not self.stop.is_set():
                    if proc.poll() is not None:
                        raise RuntimeError(f'OV2.5 exited, see {self.stderr}')
                    try:
                        sample = frames[-1]
                    except IndexError:
                        self.stop.wait(.05)
                        continue
                    if sample.frame == last or sample.obscured:
                        self.stop.wait(.05)
                        continue
                    last = sample.frame
                    release = next(((e.ms, e.key) for e in reversed(list(edges))
                                    if last_ms < e.ms <= sample.ms and not e.down
                                    and not e.transferred and e.key != 'move_relative'), None)
                    last_ms = sample.ms
                    start = monotonic()
                    proc.stdin.write(struct.pack('!I', len(sample.jpeg)) + sample.jpeg)
                    proc.stdin.flush()
                    label = proc.stdout.readline().strip().decode('ascii')
                    if self.stop.is_set():
                        return
                    if label not in SCENES:
                        raise RuntimeError(f'Invalid OV2.5 response {label!r}, see {self.stderr}')
                    latency = round((monotonic()-start)*1000)
                    record_scene(self.log.parent, self.history, log, sample, label, release, latency)
                    if self.activity:
                        self.activity.mark('observer', 'working', SCENES[label], frame=last, latency=latency, log=False)
        except Exception as exc:
            if not self.stop.is_set():
                self.error = exc
                if self.activity:
                    self.activity.mark('observer', 'failed', 'error', type(exc).__name__)

    def check(self):
        if self.error:
            raise ComputerUseError(f'OV2.5 observation failed: {self.error}') from self.error

    def close(self):
        self.stop.set()
        if self.process.poll() is None:
            self.process.terminate()
        self.process.wait()
        self.thread.join()
        self.process.stdin.close()
        self.process.stdout.close()
        if self.activity and not self.error:
            self.activity.mark('observer', 'waiting', 'idle')
