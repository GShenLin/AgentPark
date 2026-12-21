from threading import Event
from types import SimpleNamespace as NS

import numpy as np
from PIL import Image, ImageDraw, ImageFont
import pytest

from src.computer_use.realtime.key_prompt import PromptReader, Watch
from src.computer_use.realtime.visual_pattern import Rectangle
from src.computer_use.realtime.short_horizon import ShortHorizon
from src.computer_use.realtime.chunk_runner import ChunkRunner
from src.computer_use.realtime.action_space import ActionChunk, ChunkAction


def keycap(letter, x=140, size=33, inverted=False, framed=True):
    bg = Image.new('RGB', (360, 180), (91, 68, 74))
    draw = ImageDraw.Draw(bg)
    paper, ink = ('black', 'white') if inverted else ('white', 'black')
    if framed:
        draw.rounded_rectangle((x, 70, x+size, 70+size), 3, fill=paper, outline=ink)
    font = ImageFont.load_default(size=round(size*.75))
    bounds = font.getbbox(letter)
    draw.text((round(x+(size-bounds[2]-bounds[0])/2), round(70+(size-bounds[3]-bounds[1])/2)),
              letter, font=font, fill=ink)
    return np.asarray(bg)


def watch(control):
    return Watch(control, Rectangle(left=120, top=80, right=900, bottom=890), 90, 11)


def sample(i):
    return NS(frame=i, ms=32*i, policy=1)


@pytest.mark.parametrize('control', ['g', 'r', 'x', 'f', '7', 'k'])
@pytest.mark.parametrize('inverted', [True, False])
def test_distinct_consecutive_views_trigger_once(control, inverted):
    reader, epoch = PromptReader(), Event()
    binding = watch(control)
    def see(i, x):
        return reader.observe(keycap(control.upper(), x, inverted=inverted), binding, sample(i), epoch)
    assert see(1, 126) is None
    assert see(2, 128).watch == binding
    assert see(3, 130) is None
    for i in range(4, 8):
        assert see(i, 2) is None
    assert see(8, 160) is None
    assert see(9, 162).onset == 8


def test_plain_text_other_keys_and_scene_changes_do_not_press():
    reader, epoch, binding = PromptReader(), Event(), watch('k')
    for i, image in enumerate([keycap('K', framed=False)]*3+[keycap('R')]*3+[keycap('K')]):
        assert reader.observe(image, binding, sample(i), epoch) is None
    assert reader.observe(keycap('K'), binding, sample(8), Event()) is None


@pytest.mark.parametrize('stale', [False, True])
def test_visible_prompt_preempts_combo_only_while_fresh(stale):
    reader, epoch, binding = PromptReader(), Event(), watch('k')
    short = ShortHorizon(frozenset(), {'f', 'k'}, lambda *args: None)
    short.publish(1, None, allow_prompt=True)
    chunks = ChunkRunner()
    chunks.set_policy(ActionChunk(steps=[ChunkAction(control='f', duration_ms=500)]), [], 0.)
    assert chunks.active_controls(.01)[0] == {'f'}
    reader.observe(keycap('K'), binding, sample(1), epoch)
    hit = reader.observe(keycap('K'), binding, sample(2), epoch)
    short.offer_prompt(hit, sample(2), .06, epoch)
    short.select(NS(seq=3, match=NS(generation=1)), epoch, chunks, .24 if stale else .07, .08)
    assert chunks.active_controls(.25 if stale else .08)[0] == ({'f'} if stale else {'k'})
    assert short.history[-1]['state'] == ('stale' if stale else 'active')


def test_multi_key_watch_triggers_alternate_qte_and_records_unwatched_keycap():
    from src.computer_use.fast_actor.learning.tactics import Interaction

    # 1. Watching only 'e' while framed 'F' appears: does not trigger, but self-discovers 'f' in unwatched stats.
    reader, epoch = PromptReader(), Event()
    e_only = watch('e')
    assert reader.observe(keycap('F'), e_only, sample(1), epoch) is None
    assert reader.observe(keycap('F'), e_only, sample(2), epoch) is None
    assert 'f' in reader.stats().get('unwatched', {})

    # 2. Unlimited multi-key Interaction(bindings=[e, f, q, r]) triggers any watched QTE key cleanly.
    inter = Interaction(bindings=[1, 2, 3, 4], region=Rectangle(left=120, top=80, right=900, bottom=890), hold_ms=90)
    multi = inter.watch(
        {1: ['combat', 'e', 'press'], 2: ['combat', 'f', 'press'], 3: ['combat', 'q', 'press'], 4: ['combat', 'r', 'press']},
        frame=10,
    )
    assert multi.active_controls == ('e', 'f', 'q', 'r')
    reader2, epoch2 = PromptReader(), Event()
    assert reader2.observe(keycap('Q'), multi, sample(1), epoch2) is None
    hit = reader2.observe(keycap('Q'), multi, sample(2), epoch2)
    assert hit is not None and hit.watch.control == 'q'
