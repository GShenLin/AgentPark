"""Repeating a short, still-current tip is distinct from delivering new advice."""
from threading import Event

import pytest

from src.computer_use.fast_actor import advisory
from src.computer_use.fast_actor.advice_contracts import Advice
from src.computer_use.fast_actor.advisory import ParallelAdvisor
from src.computer_use.fast_actor.progress import ProgressLedger
from tests.test_computer_use_advisory import Strategy, finish_request


class Tips(Strategy):
    def __init__(self, items):
        super().__init__()
        self.items = iter(items)

    def advise(self, **kw):
        return Advice(note=next(self.items, ''))


def ready(notes=('remaining one', 'move closer', '')):
    actor = ParallelAdvisor(Tips(notes), share_image=True, progress=ProgressLedger(30))

    def view(measuring=True, scope=(1,)):
        msg = actor.consult(scope=scope, live=True, goal='check', trace=[], steering=[], cancel=Event(),
                            controls=['a'], images=[('frame', 'image/jpeg', 'data')], measuring=measuring)
        finish_request(actor)
        return msg
    assert not view(False)
    assert not view()
    assert 'remaining one' in view()
    return actor, view


def test_durable_tip_seen_on_next_decision_expires_and_is_not_double_counted():
    actor, view = ready()
    msg = view()
    assert 'move closer' in msg and 'remaining one' in msg and 'already shown' in msg
    assert 'remaining one' not in view()
    result = actor.close()
    assert result['delivered'] == len(result['deliveries']) == 2
    assert result['reminders'][0]['source'] == 2 and result['reminders'][0]['decision'] == 4
    assert result['progress']['credited_count'] == 0


@pytest.mark.parametrize('change', ['scope', 'reference', 'phase', 'expired', 'same'])
def test_no_leak_or_repetition(monkeypatch, change):
    actor, view = ready(('remaining one', 'remaining one' if change == 'same' else 'move closer'))
    if change == 'reference':
        actor.replace_references('different')
    if change == 'expired':
        original = advisory.monotonic
        monkeypatch.setattr(advisory, 'monotonic', lambda: original() + 11.)
    msg = view(measuring=change != 'phase', scope=(2,) if change == 'scope' else (1,))
    assert 'already shown' not in msg
    assert msg.count('remaining one') == int(change == 'same')
    assert actor.close()['reminders'] == []
