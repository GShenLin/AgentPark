"""Optional asynchronous model veto. Model output never introduces or enables an action."""
from __future__ import annotations

import json
from time import perf_counter

from src.runtime_cancellation import CancellationRequested
from ..fast_actor import FastActorConfig, OpenAIResponsesFastVisionClient
from ..fast_actor.turn_control import TurnCancellation


def supervise(session, reviewer=None):
    client = reviewer or OpenAIResponsesFastVisionClient(FastActorConfig())
    last_seq = 0
    due = 0.
    seen_revision = -1
    while not session.cancel.is_set() and session.calls < 8:
        with session.condition:
            revision = session.revision
            if (session.tuning.paused or (seen_revision == revision and perf_counter() < due)):
                session.condition.wait(.05)
                continue
            images = session.feedback.samples(3)
            if not images or images[-1].signal.seq == last_seq or images[-1].signal.revision != revision:
                session.condition.wait(.05)
                continue
            images = [x for x in images if x.signal.revision == revision]
            last_seq = images[-1].signal.seq
            seen_revision = revision
            session.calls += 1
        cancel = TurnCancellation(session.cancel, session, revision)
        start = perf_counter()
        try:
            result = client.review(prompt_text='Report finding=true if this STOP condition is visible: '+session.stop_if,
                                   images=[(f'ROI +{item.at_ms}ms; controls sampled at evaluation: '
                                            +json.dumps(item.signal.controls), 'image/jpeg', item.image()) for item in images],
                                   cancel=cancel)
        except CancellationRequested:
            if cancel.is_set():
                continue
            raise
        with session.condition:
            if cancel.is_set():
                continue
            session.reviews.append(dict(summary=result.summary, finding=result.finding, revision=revision,
                                        seq=[images[i-1].signal.seq for i in result.frame_ids],
                                        model_ms=round((perf_counter()-start)*1000)))
            if result.finding:
                session.pause('review_finding')
        due = perf_counter()+3
