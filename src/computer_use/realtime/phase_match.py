"""Motion phase proposals from aligned subject tracks, not screen-fixed regions."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass

import numpy as np
from pydantic import Field
from .policy import Contract
from .impact import TimingProposal
from .replay_kernel import descriptor, triplet, variants


class View(Contract):
    subject: int = Field(gt=0)
    anchor: int
    lead_ms: int = Field(ge=80, le=2000)
    span_ms: int = Field(ge=100, le=400)
    poses: str = Field(pattern='^[0-9a-f]{1200}$')
    threshold: float = Field(gt=0, le=1)
    margin: float = Field(ge=0)


class NamedView(View):
    source: str
    verified: bool = False


class Study(Contract):
    frame: int
    at_ms: int
    tested: int = Field(ge=0)
    passes: int = Field(ge=0)
    candidates: list[View]
    timing: TimingProposal | None = None

    def summary(self):
        return dict(frame=self.frame, at_ms=self.at_ms, tested=self.tested, passes=self.passes,
                    timing=self.timing.describe() if self.timing else None,
                    candidates=[v.model_dump(exclude={'poses'}) for v in self.candidates])


@dataclass(frozen=True)
class Match:
    item: int
    subject: int
    contact: int
    score: float
    mirror: bool
    tempo: float
    scale_pair: tuple[int, int]


class Phases:
    def __init__(self):
        self.history = {}
        self.stage = {}
        self.proposals = {}
        self.seen = deque(maxlen=100)
        self.segment = None
        self.templates = []
        self.matrix = None
        self.frames = 0

    def install(self, templates):
        self.templates = list(templates)
        self.spans = sorted({120, 200, 280, *(v.span_ms for v in self.templates)})
        self.matrix = (np.vstack([variants(bytes.fromhex(t.poses)) for t in self.templates])
                       if self.templates else None)

    def observe(self, ms, segment, subjects):
        if segment != self.segment:
            self.history.clear()
            self.stage.clear()
            self.proposals.clear()
            self.segment = segment
        self.history = {k: v for k, v in self.history.items() if ms-v[-1][0] <= 130}
        self.stage = {k:v for k,v in self.stage.items() if k in self.history and ms <= v[1]+250}
        self.proposals = {k:v for k,v in self.proposals.items() if k in self.stage}
        queries = []
        for s in subjects:
            history = self.history.setdefault(s.number, deque(maxlen=24))
            history.append((ms, s.views))
            if self.matrix is None:
                continue
            for span in self.spans:
                raw = triplet(history, span)
                if raw is not None:
                    queries.append((s.number, span, descriptor(raw)))
        if not queries:
            return []
        self.frames += 1
        scores = (np.stack([q[-1] for q in queries]) @ self.matrix.T).reshape(len(queries), 2, -1, 4)
        best = {}
        for i, view in enumerate(self.templates):
            slab = scores[:, :, i, :]
            for index, (_, duration, _) in enumerate(queries):
                if not .65 <= duration/view.span_ms <= 1.55:
                    slab[index] = -1
            peak = int(slab.argmax())
            q, rest = divmod(peak, 8)
            zoom, ref = divmod(rest, 4)
            subject, span, _ = queries[q]
            tempo = span/view.span_ms
            score = float(slab[q, zoom, ref])
            if .65 <= tempo <= 1.55 and score >= view.threshold:
                best[i] = Match(i, subject, ms+round(view.lead_ms*tempo), round(score, 5),
                                ref >= 2, tempo, (zoom, ref % 2))
        return sorted(best.values(), key=lambda p: -p.score)

    def mark(self, subject, ms, contact, move, *, proposal=None):
        self.proposals.pop(subject, None)
        if proposal:
            self.proposals[subject] = proposal
        self.stage[subject] = (ms, contact, move)
        self.seen.append(dict(subject=subject, move=move, observed_ms=ms, contact_ms=contact))

    def describe(self, ms, subjects):
        rows = []
        for s in subjects:
            if s.number not in self.stage:
                continue
            start, contact, move = self.stage[s.number]
            fraction = (ms-start)/max(1, contact-start)
            phase = ('recovery' if ms > contact+65 else 'contact_window' if ms >= contact-65
                     else 'approach' if fraction >= .5 else 'windup')
            rows.append(dict(subject=s.number, move=move, hypothesis=phase,
                             remaining_ms=contact-ms, observed_motion=s.phase))
            if s.number in self.proposals:
                rows[-1]['prior_drop_experiment'] = self.proposals[s.number].describe()
        return rows
