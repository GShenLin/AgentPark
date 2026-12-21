"""Local matching is perception only. An authorized live drive still owns every input."""
from dataclasses import replace
from types import SimpleNamespace

import numpy as np
import pytest
from pydantic import ValidationError

from src.computer_use.contracts import ComputerUseError
from src.computer_use.fast_actor.live import Decision, live_tool
from src.computer_use.fast_actor.live_memory import LiveMemory, Scene
from src.computer_use.realtime.drive import Drive
from src.computer_use.realtime.icon_watch import IconCatalog, IconDetector, IconSample, IconWatch
from src.computer_use.realtime.policy import Box
from tests.test_computer_use_actor_plans import game, run_actor
from tests.test_computer_use_live import live, wait_for


AREA = Box(x=0, y=0, width=128, height=96)
CROP = Box(x=4, y=4, width=20, height=20)
CANVAS = np.zeros((96, 128, 3), np.uint8)
SYMBOL = np.random.default_rng(13).integers(0, 256, (20, 20, 3), dtype=np.uint8)
SAMPLE = IconSample(name='switch', region=CROP)
WATCH = IconWatch(region=AREA, bindings=[dict(name='switch', control='space')])


def frame(x=4):
    image = CANVAS.copy()
    image[4:24, x:x+20] = SYMBOL
    return image


def test_moving_symbols_stable_detection_and_release():
    symbols = IconCatalog().updated([SAMPLE], frame(), 1.)
    observer = IconDetector(symbols, WATCH, 1.)
    assert observer.observe(frame()) is None
    assert observer.observe(frame(79)) is None
    hit = observer.observe(frame(81))
    assert hit.center == (91, 14) and hit.score > .99
    assert observer.observe(frame(81)) is hit
    assert observer.observe(CANVAS) is None
    assert observer.observe(frame(81)) is None
    assert observer.observe(frame(81)) is hit
    for _ in range(3):
        assert observer.observe(CANVAS) is None
    assert observer.observe(frame(81)) is None
    assert observer.observe(frame(81)).onset == hit.onset + 1


def test_reject_ambiguous_and_faint_matches():
    copy = IconSample(name='also', region=CROP)
    icons = IconCatalog().updated([SAMPLE, copy], frame(), 1.)
    watch = IconWatch(region=AREA, confirmations=1, bindings=[*WATCH.bindings, dict(name='also', control='w')])
    assert IconDetector(icons, watch, 1.).observe(frame()) is None
    observer = IconDetector(icons, WATCH, 1.)
    for _ in range(5):
        assert observer.observe(frame() // 20) is None


def test_example_bounds_and_missing_slot():
    with pytest.raises(ValidationError):
        IconSample(name='bad', region=dict(x=0, y=0, width=129, height=20))
    with pytest.raises(ComputerUseError):
        IconDetector(IconCatalog(), WATCH, 1.)
    for image in (CANVAS, frame()[:10]):
        with pytest.raises(ComputerUseError):
            IconCatalog().updated([SAMPLE], image, 1.)
    with pytest.raises(ComputerUseError):
        IconCatalog().updated([SAMPLE, SAMPLE], frame(), 1.)
    icons = IconCatalog().updated([SAMPLE], frame(), 1.)
    with pytest.raises(ComputerUseError):
        IconDetector(icons, WATCH.model_copy(update=dict(region=Box(x=5, y=5, width=12, height=12))), 1.)
    assert not icons.get('switch').flags.writeable
    assert icons.get('switch').shape == (20, 20)


def test_saved_icons_are_scoped_and_unauthorized_controls_are_rejected():
    memory = LiveMemory()
    scene = Scene('test', ('window', 1), (AREA, None, None), frozenset(['space']))
    plan = SimpleNamespace(learned_icons=['switch'], icons=IconCatalog().updated([SAMPLE], frame(), 1.),
                           metrics={}, reserve_changed=False)
    memory.remember(scene, plan)
    for other in (replace(scene, owner='another'), replace(scene, controls=frozenset(['w'])),
                  replace(scene, viewport=(CROP, None, None)), replace(scene, window=('window', 2))):
        memory.bind(other, plan)
        assert not plan.icons.names()
    memory.bind(scene, plan)
    assert plan.icons.names() == ['switch']
    drive = Drive(view='pan', keys=[], icon_watch=WATCH)
    for area, allowed in ((CROP, ['space']), (AREA, ['w'])):
        with pytest.raises(ComputerUseError):
            drive.authorize(SimpleNamespace(area=area, controls=allowed))
    props = live_tool(['move_relative'])['parameters']['properties']['drive']['properties']
    assert 'icon_watch' not in props
    props = live_tool(['w'])['parameters']['properties']['drive']['properties']
    obj = next(t for t in props['icon_watch']['anyOf'] if 'properties' in t)
    assert obj['properties']['bindings']['items']['properties']['control']['enum'] == ['w']


def test_optional_finish_stops_approach_and_observes_after_the_press():
    from src.computer_use.realtime.icon_watch import IconHit
    from tests.test_computer_use_live_cadence import scheduler_fixture, REGION

    writer, edges, tick = scheduler_fixture()
    watch = IconWatch(region=REGION, bindings=[dict(name='door', control='mouse_left', hold_ms=80)],
                      finish_after_ms=370)
    writer.pending = 1, Drive(view='pan', keys=['w'], review_ms=4000, icon_watch=watch,
                              chunk=dict(steps=[dict(control='d', at_ms=900, duration_ms=150)]))
    tick(1.)
    stale = writer.visual.review
    hit = IconHit(0, .99, (14, 14), 1)
    tick(1.2, icon_hit=hit)
    assert stale.is_set() and writer.down == {'mouse_left'}
    tick(1.3, icon_hit=hit)
    assert not writer.down
    assert writer.awaiting_feedback_frame(1.64)
    assert not writer.awaiting_feedback_frame(1.66)
    tick(1.96, icon_hit=hit)
    assert not writer.down
    assert edges == [('w', True), ('w', False), ('mouse_left', True), ('mouse_left', False)]
    assert writer.review_snapshot()['recent_icons'][0]['review_after_ms'] == 450


def test_reuse_transfers_only_explicit_icon_watch_with_current_authorization():
    drive = Drive(view='pan', keys=['w'], keys_ms=290)
    select = Decision(kind='drive', summary='approach', drive=drive, reuse_icons=True)
    with pytest.raises(ComputerUseError, match='No previous'):
        select.resolve([], [], [])
    policy = select.resolve([], [], [], prior_watch=WATCH)
    assert policy.icon_watch == WATCH and policy.keys_ms == 290
    assert drive.icon_watch is None
    with pytest.raises(ComputerUseError):
        policy.authorize(SimpleNamespace(area=AREA, controls=['w']))
    untouched = Decision(kind='drive', summary='turn', drive=drive)
    assert untouched.resolve([], [], [], prior_watch=WATCH).icon_watch is None
    with pytest.raises(ValidationError):
        Decision(kind='drive', summary='ambiguous', drive=dict(view='pan', keys=[], icon_watch=WATCH),
                 reuse_icons=True)
    with pytest.raises(ValidationError):
        Decision(kind='done', summary='invalid', reuse_icons=True)
    assert 'reuse_icons' not in live_tool(['move_relative'])['parameters']['properties']


def test_actor_learns_on_review_and_only_writer_presses_once(game):
    service, backend = game
    calls = []
    drive = Drive(view='pan', keys=[], icon_watch=WATCH)

    def decide(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            return Decision(kind='drive', summary='associate example', drive=drive, remember_icons=[SAMPLE])
        wait_for(lambda: len(backend.events) >= 2)
        if len(calls) == 2:
            assert 'reuse_icons=true' in kwargs['prompt_text']
            return Decision(kind='drive', summary='same prompt still visible',
                            drive=Drive(view='pan', keys=[]), reuse_icons=True)
        return Decision(kind='done', summary='verified')

    result = run_actor(service, SimpleNamespace(decide_live=decide), gameplay=live(service, ['space']))
    assert result.status == 'completed', result
    assert backend.events == [('space', True), ('space', False)] and len(backend.writers) == 1
    assert 'switch' in calls[-1]['prompt_text']
    event, = result.turn_timings[0].reflex['icon_events']
    assert event['presses'] == {'space': 1}
    assert event['name'] == 'switch' and event['age_ms'] >= 0
