"""Tests for TerminalScreen contract validation, admission, persistence, and watcher stability."""
from __future__ import annotations

import base64
import json
from threading import Event
from types import SimpleNamespace as NS

import cv2
import numpy as np
from pydantic import ValidationError
import pytest

from src.computer_use.fast_actor.learning.archive import Archive, Journal, write_record
from src.computer_use.fast_actor.learning.contracts import Debrief, LearningOptions, Stage
from src.computer_use.fast_actor.learning.recording import Clip, Episode, Sample
from src.computer_use.fast_actor.learning.strategy import Strategy
from src.computer_use.fast_actor.terminal_screen import (
    MAX_TERMINAL_SCREENS,
    TerminalScreen,
    TerminalScreenWatcher,
    build_terminal_screen,
    decode_terminal_signature,
    extract_terminal_signature,
    merge_terminal_screens,
)
from src.computer_use.fast_actor.vision_client import OpenAIResponsesFastVisionClient
from src.computer_use.realtime.trajectory import Motion


def structured_scene(seed: int, size: tuple[int, int] = (288, 512)) -> np.ndarray:
    """Create a deterministic, spatially rich BGR frame with strong gradients across all 4 quadrants."""
    h, w = size
    rng = np.random.default_rng(seed)
    img = np.full((h, w, 3), 24, dtype=np.uint8)
    for _ in range(42):
        x0 = int(rng.integers(8, w - 48))
        y0 = int(rng.integers(8, h - 36))
        x1 = min(w - 4, x0 + int(rng.integers(24, 96)))
        y1 = min(h - 4, y0 + int(rng.integers(18, 72)))
        color = tuple(int(c) for c in rng.integers(90, 245, size=3))
        cv2.rectangle(img, (x0, y0), (x1, y1), color, thickness=int(rng.integers(2, 5)))
    for _ in range(18):
        p1 = (int(rng.integers(10, w - 10)), int(rng.integers(10, h - 10)))
        p2 = (int(rng.integers(10, w - 10)), int(rng.integers(10, h - 10)))
        color = tuple(int(c) for c in rng.integers(110, 255, size=3))
        cv2.line(img, p1, p2, color, thickness=3)
    return img


def encode_jpeg(bgr: np.ndarray, quality: int = 88) -> bytes:
    ok, data = cv2.imencode('.jpg', bgr, [cv2.IMWRITE_JPEG_QUALITY, quality])
    assert ok
    return data.tobytes()


def _clip_with_jpegs(frames: list[tuple[int, bytes]]) -> Clip:
    samples = tuple(
        Sample(
            frame=fid,
            ms=fid * 30,
            segment=1,
            jpeg=jpg,
            level=None,
            loss=None,
            motion=Motion((0.0, 0.0, 1.0), ()),
            policy=10,
        )
        for fid, jpg in frames
    )
    return Clip(samples, (), (), (), movement_keys=frozenset({'w', 'a', 's', 'd'}))


def _assessment_payload(*, outcome: str, evidence_frame: int, terminal_evidence: dict) -> dict:
    return dict(
        outcome=outcome,
        evidence_frame=evidence_frame,
        terminal_evidence=terminal_evidence,
        evidence=f'frame {evidence_frame} observation',
        hypothesis='navigation hazard observed',
        uncertainty='approach angle',
        encounters=[],
        change='avoid drop ledge and test alternate route',
        plan=dict(
            objective='cross corridor safely',
            tactic='keep clear of drop edge',
            verify='reach opposite landing',
            abandon_if='blocked path',
        ),
        designs=[],
        public_question=None,
        resume=True,
        renewal=dict(basis='new_branch', replaces=None, difference='alternate route'),
        false_alarms=[],
        strikes=[],
        counter_proposals=[],
    )


def _fake_result():
    reflex = dict(debrief_requested=True, visual_events=[], interrupted_policies=[], withheld_states=[])
    return NS(
        status='blocked',
        trace=['frame 5652 debrief: visible terminal state'],
        interrupt_reason=None,
        turn_timings=[NS(reflex=reflex)],
    )


def test_terminal_screen_contract_strictly_rejects_corrupt_signatures_and_journals(tmp_path):
    """Corrupt base64, wrong length, zero-energy, and degenerate signatures fail explicitly without silent drops."""
    short_b64 = base64.b64encode(b'\x01' * 128).decode('ascii')
    zero_b64 = base64.b64encode(bytes(8 * 12 * 20)).decode('ascii')
    constant_b64s = [
        base64.b64encode(bytes([val]) * (8 * 12 * 20)).decode('ascii')
        for val in (1, 127, 128, 129, 255)
    ]
    unscaled_zero_mean = np.zeros((8, 12, 20), dtype=np.int8)
    unscaled_zero_mean[0, :, :] = 10
    unscaled_zero_mean[1, :, :] = -10
    unscaled_b64 = base64.b64encode(unscaled_zero_mean.tobytes()).decode('ascii')
    localized = np.zeros((8, 12, 20), dtype=np.int8)
    localized[0, :4, :4] = 127
    localized[1, :4, :4] = -127  # Zero-mean & peak=127, but energy only in top-left quadrant -> fails >=3 quadrants.
    localized_b64 = base64.b64encode(localized.tobytes()).decode('ascii')

    for bad_sig in ('!' * 2560, '非ascii' * 30, short_b64, zero_b64, *constant_b64s, unscaled_b64, localized_b64):
        with pytest.raises(ValidationError):
            TerminalScreen(signature=bad_sig)
        with pytest.raises(ValueError):
            decode_terminal_signature(bad_sig)
        with pytest.raises(ValidationError):
            Journal.model_validate(dict(
                application='d' * 64, latest=1, plan=None, reviews=[], references=[],
                terminal_screens=[dict(signature=bad_sig, state='visible_defeat')],
            ))

    # Corrupt terminal_screens entry in a persisted Journal JSON must raise on Archive.restore().
    app_id = 'e' * 64
    archive = Archive(tmp_path / 'profile.json', app_id)
    archive.path.parent.mkdir(parents=True, exist_ok=True)
    archive.path.write_text(json.dumps(dict(
        application=app_id, latest=1, plan=None, reviews=[], references=[],
        terminal_screens=[dict(signature='!' * 2560, state='visible_defeat', source_attempt=1)],
    )), encoding='utf-8')
    with pytest.raises(ValidationError):
        archive.restore(Strategy())

    # Valid legacy Journal JSON omitting terminal_screens still restores cleanly.
    legacy_app = 'c' * 64
    legacy_path = tmp_path / 'learning' / f'{legacy_app}.json'
    legacy_debrief = Debrief(
        outcome='uncertain', evidence_frame=10, evidence='e', hypothesis='h', uncertainty='u',
        encounters=[], change='', plan=Stage(objective='o', tactic='t', verify='v', abandon_if='a'),
        designs=[], public_question=None, resume=False,
    )
    write_record(legacy_path, Journal(application=legacy_app, latest=1, plan=None, reviews=[legacy_debrief], references=[]))
    restored_legacy = Strategy()
    Archive(tmp_path / 'profile.json', legacy_app).restore(restored_legacy)
    assert restored_legacy.terminal_screens == []


def test_admission_persistence_scoping_and_degenerate_rejection(tmp_path):
    """Only formally admitted visible_defeat displayed_frame signatures persist, pixel-free and app-scoped."""
    gameplay_img = structured_scene(11)
    defeat_img = structured_scene(99)
    black_img = np.zeros((288, 512, 3), dtype=np.uint8)
    dark_noise_img = np.random.default_rng(7).integers(0, 8, (288, 512, 3), dtype=np.uint8)
    solid_tint_img = np.full((288, 512, 3), (0, 0, 160), dtype=np.uint8)
    corner_flash_img = np.zeros((288, 512, 3), dtype=np.uint8)
    cv2.rectangle(corner_flash_img, (12, 12), (120, 96), (255, 255, 255), thickness=4)

    for bad in (black_img, dark_noise_img, solid_tint_img, corner_flash_img):
        assert extract_terminal_signature(bad) is None
        assert build_terminal_screen(encode_jpeg(bad)) is None
    assert build_terminal_screen(b'\xff\xd8\xff\xd9') is None

    clip = _clip_with_jpegs([
        (5500, encode_jpeg(gameplay_img)),
        (5652, encode_jpeg(defeat_img)),
    ])
    ep = Episode((1280, 720), None, (), frozenset(), ['w', 'a', 's', 'd', 'space'])
    ep.clip = lambda *a, **kw: clip  # type: ignore[method-assign]

    # Non-defeat voluntary_release must NOT store a terminal screen reference.
    client = OpenAIResponsesFastVisionClient.__new__(OpenAIResponsesFastVisionClient)
    voluntary = _assessment_payload(
        outcome='voluntary_release',
        evidence_frame=5500,
        terminal_evidence=dict(
            state='voluntary_release',
            source='displayed_frame',
            frame=5652,
            visible_fact='Voluntary pause for review.',
        ),
    )
    client._request_function = lambda **_: json.dumps(voluntary)
    strategy = Strategy()
    strategy.learn(
        episode=ep, result=_fake_result(), assistance={},
        options=LearningOptions(), goal='reach landmark', client=client, cancel=Event(),
    )
    assert strategy.terminal_screens == []

    # Formally admitted visible_defeat displayed_frame stores compact pixel-free signature.
    admitted = _assessment_payload(
        outcome='defeat',
        evidence_frame=5652,
        terminal_evidence=dict(
            state='visible_defeat',
            source='displayed_frame',
            frame=5652,
            visible_fact='Frame 5652 directly shows the terminal defeat overlay.',
        ),
    )
    client._request_function = lambda **_: json.dumps(admitted)
    strategy.learn(
        episode=ep, result=_fake_result(), assistance={},
        options=LearningOptions(), goal='reach landmark', client=client, cancel=Event(),
    )
    assert len(strategy.terminal_screens) == 1
    assert strategy.terminal_screens[0].state == 'visible_defeat'
    assert strategy.terminal_screens[0].source_attempt == 2

    # Deduplication keeps identical re-admissions bounded without duplicating.
    strategy.learn(
        episode=ep, result=_fake_result(), assistance={},
        options=LearningOptions(), goal='reach landmark', client=client, cancel=Event(),
    )
    assert len(strategy.terminal_screens) == 1
    assert strategy.terminal_screens[0].source_attempt == 3

    # Persist via Archive -> verify no raw JPEG bytes and strict per-application isolation.
    app_a, app_b = 'a' * 64, 'b' * 64
    archive_a = Archive(tmp_path / 'profile.json', app_a)
    archive_a.save(strategy)
    assert '/9j/' not in archive_a.path.read_text(encoding='utf-8')

    restored_a = Strategy()
    archive_a.restore(restored_a)
    assert len(restored_a.terminal_screens) == 1
    next_ep = restored_a.begin((1280, 720), ['w', 'space'], None)
    assert next_ep.terminal_screens.has_references is True
    assert next_ep.terminal_screens.reference_count == 1

    restored_b = Strategy()
    Archive(tmp_path / 'profile.json', app_b).restore(restored_b)
    assert restored_b.terminal_screens == []
    assert restored_b.begin((1280, 720), ['w', 'space'], None).terminal_screens.has_references is False

    # Merge limit respected across distinct terminal screens.
    screens: list[TerminalScreen] = []
    for seed in range(200, 212):
        item = build_terminal_screen(encode_jpeg(structured_scene(seed)), source_attempt=seed)
        assert item is not None
        screens = merge_terminal_screens(screens, item)
    assert len(screens) == MAX_TERMINAL_SCREENS


def test_watcher_stability_anti_examples_non_informative_latch_and_recovery():
    """Non-informative frames never unlatch or act as startup prelude; genuine recovery allows 2nd terminal."""
    gameplay_a = structured_scene(1)
    gameplay_b = structured_scene(2)
    defeat = structured_scene(77)
    ref = build_terminal_screen(encode_jpeg(defeat), source_attempt=1)
    assert ref is not None

    black = np.zeros_like(defeat)
    uniform = np.full_like(defeat, 100)
    corner = np.zeros_like(defeat)
    cv2.rectangle(corner, (12, 12), (120, 96), (255, 255, 255), thickness=4)

    # 1) Non-informative frames (black/uniform/corner) between two blocks of same terminal screen MUST NOT unlatch;
    #    only genuine different gameplay scene unlatches (emitting 'exited') and allows a second 'entered' match.
    for label, middle, expected in (
        ('black', black, [(4, 'entered')]),
        ('uniform', uniform, [(4, 'entered')]),
        ('corner', corner, [(4, 'entered')]),
        ('gameplay', gameplay_a, [(4, 'entered'), (7, 'exited'), (10, 'entered')]),
    ):
        w = TerminalScreenWatcher((ref,))
        hits = []
        for fid, img in enumerate([gameplay_a] + [defeat] * 3 + [middle] * 3 + [defeat] * 3, 1):
            ev = w.observe(fid, fid * 55, 1, img)
            if ev is not None:
                hits.append((ev.frame, ev.transition))
        assert hits == expected, f'{label}: got {hits}, expected {expected}'

    # 2) Non-informative frames at episode start MUST NOT act as initial gameplay prelude.
    for prelude in (black, uniform, corner):
        w = TerminalScreenWatcher((ref,))
        hits = [
            ev.frame for fid, img in enumerate([prelude] * 3 + [defeat] * 3, 1)
            if (ev := w.observe(fid, fid * 55, 1, img)) is not None
        ]
        assert hits == [] and w.is_active is True

    # 3) Anti-examples (black, noise, tint, blur, abrupt different scene, fast pan, short flashes, gaps) never trigger.
    watcher = TerminalScreenWatcher((ref,))
    assert watcher.observe(1, 100, 1, gameplay_a) is None
    for i in range(6):
        assert watcher.observe(10 + i, 200 + i * 40, 1, black) is None
        noise = np.random.default_rng(i).integers(0, 8, defeat.shape, dtype=np.uint8)
        assert watcher.observe(20 + i, 500 + i * 40, 1, noise) is None
        assert watcher.observe(30 + i, 800 + i * 40, 1, np.full_like(defeat, (0, 0, 180))) is None
        assert watcher.observe(40 + i, 1100 + i * 40, 1, cv2.GaussianBlur(defeat, (51, 51), 0)) is None
        assert watcher.observe(50 + i, 1400 + i * 40, 1, gameplay_b) is None
        assert watcher.observe(60 + i, 1700 + i * 40, 1, np.roll(defeat, shift=48 + i * 24, axis=1)) is None

    # 2-frame flash, <100ms 3-frame burst, black interruption mid-candidate, and >180ms segment break.
    assert watcher.observe(70, 2000, 1, defeat) is None
    assert watcher.observe(71, 2050, 1, defeat) is None
    assert watcher.observe(72, 2100, 1, black) is None  # Non-informative interrupts candidate streak!
    assert watcher.observe(73, 2150, 1, defeat) is None
    assert watcher.observe(74, 2180, 1, defeat) is None  # 2nd frame only
    assert watcher.observe(75, 2210, 1, defeat) is None  # 60ms < 100ms
    assert watcher.observe(76, 2240, 1, gameplay_a) is None
    assert watcher.observe(80, 2300, 1, defeat) is None
    assert watcher.observe(81, 2350, 1, defeat) is None
    assert watcher.observe(82, 2600, 2, defeat) is None  # 250ms gap + segment 2 resets streak to 1
    assert watcher.observe(83, 2650, 2, defeat) is None
    match1 = watcher.observe(84, 2710, 2, defeat)
    assert match1 is not None and match1.onset_frame == 82 and match1.frame == 84

    # Flicker and capture discontinuity while latched do NOT unlatch.
    assert watcher.observe(85, 2750, 2, gameplay_a) is None
    assert watcher.observe(86, 2790, 2, defeat) is None
    for i in range(4):
        assert watcher.observe(90 + i, 3200 + i * 40, 3, defeat) is None
    assert watcher.is_active is True

    # Episode starting directly on terminal screen latches silently, emits 'exited' on genuine recovery, then 'entered'.
    start_on_term = TerminalScreenWatcher((ref,))
    for i in range(5):
        assert start_on_term.observe(1 + i, 100 + i * 50, 1, defeat) is None
    assert start_on_term.is_active is True
    recovery_events = [
        ev for i in range(4)
        if (ev := start_on_term.observe(20 + i, 500 + i * 50, 1, gameplay_a)) is not None
    ]
    assert len(recovery_events) == 1
    assert recovery_events[0].transition == 'exited' and recovery_events[0].onset_frame == 20 and recovery_events[0].frame == 22
    assert start_on_term.is_active is False
    assert start_on_term.observe(30, 900, 1, defeat) is None
    assert start_on_term.observe(31, 950, 1, defeat) is None
    reentered = start_on_term.observe(32, 1010, 1, defeat)
    assert reentered is not None and reentered.transition == 'entered'
