import numpy as np
import pytest

from src.computer_use.fast_actor.passage_sequence import PassageSequence
from tests.test_computer_use_navigation_recovery import history, observe


def pictures(n=10):
    rng = np.random.default_rng(411)
    return rng.integers(0, 255, (n, 180, 320), dtype=np.uint8)


def test_sequence_is_a_reminder_only_with_real_movement():
    views = pictures()
    h = history()
    for i, view in enumerate([*views, *views[:4]], 1):
        observe(h, i, view)
    assert 'frames 10 to 40' in h.exploration.hint
    assert not h.exploration.stack and not h.exploration.reference
    observe(h, 15, views[5], keys=(), dispatched=['move_relative'], relative_counts=(100, 0))
    assert not h.exploration.hint and len(h.exploration.sequence.samples) == 14
    observe(h, 16, views[6], player_assisted=True)
    assert not h.exploration.sequence.samples


@pytest.mark.parametrize('order', [[3, 2, 1, 0], [0, 2, 1, 3], [0, 0, 0, 0]])
def test_reordered_views_or_single_stationary_scene_do_not_identify_a_passage(order):
    views = pictures()
    mem = PassageSequence()
    for i, view in enumerate([*views, *views[order]]):
        assert mem.observe(i, view) is None


def test_ambiguous_history_and_static_overlay_are_not_a_route():
    mem = PassageSequence()
    views = pictures()
    for i, view in enumerate([*views, *views, *views[:4]]):
        result = mem.observe(i, view)
    assert result is None
    assert mem.observe(25, np.zeros_like(views[0])) is None
    assert not mem.samples
    views[:, 25:] = 0
    for i, view in enumerate([*views, *views[:4]]):
        assert mem.observe(i, view) is None
