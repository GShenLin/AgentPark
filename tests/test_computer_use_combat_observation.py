"""Pure combat observation timing, real-trace replay, and counterexample tests."""
from __future__ import annotations

import cv2
import numpy as np

from src.computer_use.realtime.combat_observation import (
    LOSS_CONFIRM_MS,
    CombatObservationTracker,
)
from src.computer_use.realtime.drive import DriveMatch
from src.computer_use.realtime.observed_meter import Meter, Palette, Symbol, descriptor
from src.computer_use.realtime.policy import Signal, Tuning
from src.computer_use.realtime.visual_pattern import Rectangle


def make_meter(width: int = 320, height: int = 160) -> Meter:
    img = np.zeros((height, width, 3), dtype=np.uint8)
    cv2.rectangle(img, (20, 120), (34, 134), (235, 235, 235), 2)
    marker_box = Rectangle(left=56, top=738, right=115, bottom=850)
    vec, strength = descriptor(img[marker_box.slice(img.shape)])
    symbol = Symbol(
        box=marker_box,
        gradient=vec.tolist(),
        contrast=strength * 0.5,
        similarity=0.72,
    )
    bar_box = Rectangle(left=140, top=762, right=520, bottom=812)
    return Meter(
        name='test_bar',
        width=width,
        height=height,
        marker=symbol,
        box=bar_box,
        palette=Palette(hue=None, value=160, saturation=60),
        min_loss=0.06,
    )


def meter_frame(level: float | None, *, obscured: bool = False, width: int = 320, height: int = 160) -> np.ndarray:
    img = np.zeros((height, width, 3), dtype=np.uint8)
    if level is None and not obscured:
        return img
    cv2.rectangle(img, (20, 120), (34, 134), (235, 235, 235), 2)
    x0, x1 = round(0.140 * width), round(0.520 * width)
    y0, y1 = round(0.762 * height), round(0.812 * height)
    if obscured:
        img[y0:y1, x0:x0 + 14] = (230, 230, 230)
        img[y0:y1, x0 + 40:x1 - 5] = (230, 230, 230)
    elif level > 0:
        fill_w = max(1, round((x1 - x0) * level))
        img[y0:y1, x0:x0 + fill_w] = (230, 230, 230)
    return img


def push_drive(writer, ts: float, *, generation: int = 1, seq: int | None = None):
    original = writer.clock
    writer.clock = lambda: ts
    match = DriveMatch(
        score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0,
        generation=generation, offset=None,
    )
    signal = Signal(
        revision=1, seq=round(ts * 1000) if seq is None else seq,
        captured=ts, arrived=ts, since=1.0, streak=2,
        match=match, controls=(),
    )
    try:
        writer.tick(signal, 1, Tuning(), lambda: False)
    finally:
        writer.clock = original
    return signal


def test_r160_timeline_replay_zero_vfx_and_sustained_anchor_loss():
    """Replay R160 visibility sequence: transient occlusion/dropout and 1.25s zero stay valid; sustained loss fires once."""
    tracker = CombatObservationTracker()
    events = []

    for i in range(12):
        ev = tracker.observe(15000 + i * 2, 267800 + i * 50, 59, 0.75, combat_context=True)
        assert ev is None and not tracker.is_lost

    # Span 8: 132ms VFX occlusion (obscured=True) -> marker still visible, never triggers.
    for i in range(3):
        ev = tracker.observe(15398 + i * 2, 268481 + i * 66, 59, None, obscured=True, combat_context=True)
        assert ev is None and not tracker.is_lost

    # Span 10: 52ms 2-frame transient marker dropout -> must NOT trigger.
    assert tracker.observe(15470, 268700, 59, 0.55, combat_context=True) is None
    assert tracker.observe(15472, 268740, 59, None, obscured=False, combat_context=True) is None
    assert tracker.observe(15475, 268792, 59, None, obscured=False, combat_context=True) is None
    assert tracker.observe(15477, 268826, 59, 0.525, combat_context=True) is None
    assert not tracker.is_lost

    # Span 11->12: 0.0375 drops to 0.0 and persists for 1248ms while player is still alive & dodging.
    assert tracker.observe(15675, 268900, 59, 0.0375, combat_context=True) is None
    t = 268950
    for i in range(25):
        t += 50
        ev = tracker.observe(15686 + i * 2, t, 59, 0.0, combat_context=True)
        assert ev is None and not tracker.is_lost

    # Span 13: independent HUD anchor disappears continuously (dt <= 180ms).
    absent_start = t + 168
    absent_times = [absent_start, absent_start + 51, absent_start + 83, absent_start + 152,
                    absent_start + 238, absent_start + 368, absent_start + 418, absent_start + 466,
                    absent_start + 520, absent_start + 580]
    for idx, ms in enumerate(absent_times):
        ev = tracker.observe(15765 + idx * 3, ms, 59, None, obscured=False, combat_context=True)
        if ev is not None:
            events.append(ev)

    assert len(events) == 1
    loss = events[0]
    assert loss.absent_since_ms == absent_start
    assert loss.duration_ms >= LOSS_CONFIRM_MS
    assert loss.last_visible_level == 0.0
    assert tracker.is_lost is True


def test_r160_real_segmented_trace_invalidates_before_p103_activation():
    """Verbatim R160 P101-P103 trace (seg 59->60->61): 217ms break + 7 valid 0.0 over 232ms -> invalidates before P103."""
    r160_tail = (
        (15675, 273433, 59, 0.0375, False), (15677, 273465, 59, 0.0375, False),
        (15678, 273496, 59, 0.0375, False), (15680, 273530, 59, 0.0375, False),
        (15682, 273563, 59, 0.0375, False), (15684, 273598, 59, 0.0375, False),
        (15686, 273631, 59, 0.0, False), (15688, 273664, 59, 0.0, False),
        (15691, 273732, 59, 0.0, False), (15693, 273763, 59, 0.0, False),
        (15695, 273798, 59, 0.0, False), (15697, 273831, 59, 0.0, False),
        (15700, 273880, 59, 0.0, False),
        # 233ms discontinuity -> seg 60
        (15712, 274113, 60, 0.0, False), (15714, 274146, 60, 0.0, False),
        (15716, 274182, 60, 0.0, False), (15718, 274215, 60, 0.0, False),
        (15720, 274249, 60, 0.0, False), (15722, 274280, 60, 0.0, False),
        (15725, 274331, 60, 0.0, False), (15731, 274430, 60, 0.0, False),
        # 217ms discontinuity -> seg 61: 7 consecutive valid 0.0 over 232ms, then sustained absence
        (15744, 274647, 61, 0.0, False), (15746, 274681, 61, 0.0, False),
        (15748, 274715, 61, 0.0, False), (15749, 274748, 61, 0.0, False),
        (15752, 274798, 61, 0.0, False), (15754, 274848, 61, 0.0, False),
        (15756, 274879, 61, 0.0, False),
        (15765, 275047, 61, None, False), (15768, 275098, 61, None, False),
        (15770, 275130, 61, None, False), (15774, 275199, 61, None, False),
        (15779, 275285, 61, None, False), (15785, 275415, 61, None, False),
        (15787, 275465, 61, None, False), (15789, 275513, 61, None, False),
        (15791, 275548, 61, None, False), (15828, 276226, 61, None, False),
        (15864, 276830, 61, None, False), (15868, 276900, 61, None, False),
    )
    tracker = CombatObservationTracker()
    events = []
    for frame, ms, seg, level, obscured in r160_tail:
        ev = tracker.observe(frame, ms, seg, level, obscured=obscured, combat_context=True)
        if level is not None:
            assert ev is None and not tracker.is_lost
        if ev is not None:
            events.append(ev)

    assert len(events) == 1
    loss = events[0]
    assert loss.frame == 15789
    assert loss.ms == 275513
    assert loss.ms < 276226  # Strictly before bogus defeat-screen forecast f15828
    assert loss.ms < 276830  # Strictly before stale P103 activation f15864
    assert loss.absent_since_frame == 15765
    assert loss.last_visible_frame == 15756
    assert loss.last_visible_level == 0.0
    assert tracker.is_lost is True


def test_r165_real_fragmented_tail_does_not_bridge_segments_or_false_trigger():
    """Verbatim R165 P70-P71 tail (seg 82->87): 250ms max same-seg absence + 275/932ms breaks -> insufficient evidence."""
    r165_tail = (
        (12366, 221783, 82, 0.6125, False), (12368, 221817, 82, 0.6125, False),
        (12370, 221850, 82, 0.6125, False), (12373, 221901, 82, 0.6125, False),
        (12375, 221935, 82, 0.4625, False), (12380, 222017, 82, None, True),
        (12383, 222066, 82, None, True), (12389, 222167, 82, 0.4625, False),
        (12393, 222238, 82, 0.4625, False), (12397, 222301, 82, 0.4625, False),
        (12399, 222338, 82, 0.4625, False), (12404, 222418, 82, 0.4625, False),
        (12444, 223133, 83, 0.3625, False), (12446, 223167, 83, 0.35, False),
        (12448, 223201, 83, 0.35, False), (12449, 223233, 83, 0.35, False),
        (12451, 223269, 83, 0.35, False), (12455, 223335, 83, 0.2375, False),
        (12463, 223484, 83, 0.2375, False), (12469, 223584, 83, 0.2375, False),
        (12472, 223633, 83, 0.2375, False), (12475, 223683, 83, 0.2375, False),
        (12482, 223801, 83, 0.2375, False),
        # seg 84: 1-frame transient dropout before HUD returns in seg 85
        (12495, 224033, 84, 0.1, False), (12497, 224067, 84, 0.1, False),
        (12499, 224101, 84, 0.1, False), (12501, 224151, 84, 0.1, False),
        (12504, 224201, 84, None, False),
        # seg 85: 4 visible (166ms) then only 5 absent (250ms) before 275ms break
        (12515, 224400, 85, 0.1, False), (12516, 224432, 85, 0.1, False),
        (12522, 224534, 85, 0.1, False), (12524, 224566, 85, 0.1, False),
        (12526, 224617, 85, None, False), (12527, 224641, 85, None, False),
        (12531, 224718, 85, None, False), (12535, 224784, 85, None, False),
        (12540, 224867, 85, None, False),
        # seg 86 & 87: 0 visible anchors after 275ms and 932ms capture gaps
        (12554, 225142, 86, None, False), (12556, 225172, 86, None, False),
        (12559, 225237, 86, None, False), (12561, 225285, 86, None, False),
        (12566, 225385, 86, None, False),
        (12596, 226317, 87, None, False), (12599, 226367, 87, None, False),
        (12601, 226400, 87, None, False), (12603, 226433, 87, None, False),
        (12605, 226467, 87, None, False), (12611, 226567, 87, None, False),
    )
    tracker = CombatObservationTracker()
    for frame, ms, seg, level, obscured in r165_tail:
        assert tracker.observe(frame, ms, seg, level, obscured=obscured, combat_context=True) is None
    assert not tracker.is_lost


def test_counterexample_flicker_two_frame_glitch_and_sub_100ms_burst_rejected():
    """Single-frame flickers, 2-frame glitches, sub-100ms bursts, and brief 3-frame dropouts never trigger."""
    tracker = CombatObservationTracker()
    assert tracker.observe(1, 1000, 1, 0.5, combat_context=True) is None
    for i in range(15):
        assert tracker.observe(2 + i, 1050 + i * 50, 1, None, combat_context=True) is None
    assert not tracker.is_lost

    tracker = CombatObservationTracker()
    t = 2000
    for i in range(5):
        assert tracker.observe(10 + i * 2, t, 1, 0.5, combat_context=True) is None
        t += 50
        assert tracker.observe(11 + i * 2, t, 1, None, combat_context=True) is None
        t += 50
    for i in range(15):
        assert tracker.observe(30 + i, t + i * 50, 1, None, combat_context=True) is None
    assert not tracker.is_lost

    tracker = CombatObservationTracker()
    assert tracker.observe(1, 3000, 1, 0.5, combat_context=True) is None
    assert tracker.observe(2, 3120, 1, 0.5, combat_context=True) is None
    for i in range(15):
        assert tracker.observe(3 + i, 3170 + i * 50, 1, None, combat_context=True) is None
    assert not tracker.is_lost

    tracker = CombatObservationTracker()
    for i in range(5):
        assert tracker.observe(1 + i, 4000 + i * 16, 1, 0.5, combat_context=True) is None
    for i in range(15):
        assert tracker.observe(10 + i, 4100 + i * 50, 1, None, combat_context=True) is None
    assert not tracker.is_lost

    tracker = CombatObservationTracker()
    for i in range(6):
        assert tracker.observe(1 + i, 5000 + i * 50, 1, 0.5, combat_context=True) is None
    for i in range(3):
        assert tracker.observe(10 + i, 5300 + i * 50, 1, None, combat_context=True) is None
    assert tracker.observe(15, 5450, 1, 0.5, combat_context=True) is None
    assert not tracker.is_lost


def test_counterexample_non_combat_dynamic_hud_autohide_never_invalidates():
    """R160 Spans 1/3/5: full HUD visible 5-10s during normal traversal then auto-hiding must NOT trigger."""
    tracker = CombatObservationTracker()
    ms = 52000
    for i in range(40):
        ms += 100
        assert tracker.observe(2945 + i, ms, 10, 0.9625, combat_context=False) is None
    for i in range(40):
        ms += 100
        assert tracker.observe(3000 + i, ms, 10, None, obscured=False, combat_context=False) is None
    assert not tracker.is_lost

    # Prior combat followed by peaceful traversal where dynamic HUD later fades out.
    for i in range(10):
        ms += 50
        assert tracker.observe(4000 + i, ms, 10, 0.85, combat_context=True) is None
    for i in range(10):
        ms += 50
        assert tracker.observe(4100 + i, ms, 10, 0.95, combat_context=False) is None
    for i in range(20):
        ms += 50
        assert tracker.observe(4200 + i, ms, 10, None, obscured=False, combat_context=False) is None
    assert not tracker.is_lost


def test_counterexample_discontinuity_focus_gap_and_segment_switch_never_bridge():
    """Capture gaps (>180ms), segment switches, or focus pauses never manufacture observation loss."""
    tracker = CombatObservationTracker()
    for i in range(8):
        assert tracker.observe(100 + i, 1000 + i * 50, 1, 0.6, combat_context=True) is None
    assert tracker.observe(110, 1400, 1, None, combat_context=True) is None
    assert tracker.observe(111, 1700, 1, None, combat_context=True) is None
    for i in range(12):
        assert tracker.observe(112 + i, 1750 + i * 50, 1, None, combat_context=True) is None
    assert not tracker.is_lost

    for i in range(8):
        assert tracker.observe(200 + i, 3000 + i * 50, 2, 0.5, combat_context=True) is None
    for i in range(15):
        assert tracker.observe(220 + i, 3400 + i * 50, 3, None, combat_context=True) is None
    assert not tracker.is_lost


def test_counterexample_zero_reading_and_cutscene_recovery_cycle():
    """Sustained 0.0 stays valid; after HUD vanishes (cutscene) and returns, tracker recovers and re-arms."""
    tracker = CombatObservationTracker()
    ms = 1000
    for i in range(40):
        ms += 50
        assert tracker.observe(10 + i, ms, 1, 0.0, combat_context=True) is None
    assert not tracker.is_lost

    fired = []
    for i in range(16):
        ms += 50
        ev = tracker.observe(100 + i, ms, 1, None, combat_context=True)
        if ev is not None:
            fired.append(ev)
    assert len(fired) == 1 and tracker.is_lost

    ms += 50
    assert tracker.observe(200, ms, 1, 0.8, combat_context=True) is None
    assert tracker.is_lost
    ms += 50
    assert tracker.observe(201, ms, 1, 0.8, combat_context=True) is None
    assert not tracker.is_lost

    for i in range(8):
        ms += 50
        assert tracker.observe(202 + i, ms, 1, 0.7, combat_context=True) is None
    fired2 = []
    for i in range(14):
        ms += 50
        ev = tracker.observe(300 + i, ms, 1, None, combat_context=True)
        if ev is not None:
            fired2.append(ev)
    assert len(fired2) == 1 and tracker.is_lost
