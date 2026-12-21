"""Fit a horizontal gauge to labelled frames. Reject unsupported, unstable or ambiguous readings."""
from __future__ import annotations

from dataclasses import replace

import cv2
import numpy as np

from src.runtime_cancellation import raise_if_cancel_requested
from ...realtime.observed_meter import Meter, Palette, Symbol, descriptor
from ...realtime.resource_signal import ResourceHistory
from ...realtime.visual_pattern import Rectangle
from .meter_review import BarExample
from .recording import Clip


class InsufficientCalibration(ValueError):
    """No meter should be used until better evidence exists."""


def _marker(example, positives, negatives) -> Symbol:
    patch = example.marker.slice(positives[0].shape)
    if min(positives[0][patch].shape[:2]) < 4:
        raise InsufficientCalibration('Marker too small for independent visibility checks.')
    gradients, strengths = zip(*(descriptor(image[patch]) for image in positives))
    center = np.mean(gradients, axis=0)
    center /= max(.001, float(np.linalg.norm(center)))
    similarity = min(float(v @ center) for v in gradients)
    if min(strengths) < 50 or similarity < .78:
        raise InsufficientCalibration('Marker is not a consistently distinguishable symbol.')
    contrast = .60*min(strengths)
    negatives = [descriptor(image[patch]) for image in negatives]
    maximum = max([float(v @ center) for v, n in negatives if n >= contrast]+[.45])
    if similarity-maximum < .13:
        raise InsufficientCalibration('Scene content matches the proposed HUD marker.')
    return Symbol(box=example.marker, gradient=center.tolist(), contrast=contrast,
                  similarity=max(.65, (similarity+maximum)/2))


def _alignment(box: Rectangle, hue, images, targets):
    """Select a fixed start and row band by minimising labelled end-point error."""
    h, w = images[0].shape[:2]
    ys, xs = box.slice((h, w))
    width = xs.stop-xs.start
    if width < 24 or ys.stop-ys.start < 2 or width < 4*(ys.stop-ys.start):
        raise InsufficientCalibration('Meter is not a resolvable horizontal run.')
    tolerance = max(2, round(.075*width))
    left = max(0, xs.start-tolerance)
    strip = np.stack([cv2.cvtColor(im[ys, left:xs.stop], cv2.COLOR_BGR2HSV) for im in images])
    best = None
    sat = [48, 80, 112] if hue is None else [64, 96, 128]
    for saturation in sat:
        for value in (96, 128, 160, 192):
            palette = Palette(hue=hue, saturation=saturation, value=value)
            mask = palette.select(strip)
            for start in range(left, xs.start+tolerance+1):
                lengths = np.logical_and.accumulate(mask[:, :, start-left:], axis=2).sum(axis=2)
                levels = lengths/(xs.stop-start)
                errors = np.abs(levels-targets[:, None])
                good = errors.max(axis=0) <= .14
                if not good.any():
                    continue
                # Require spatial support and penalize drifting away from the proposed left edge.
                rows = np.flatnonzero(good)
                for group in np.split(rows, np.where(np.diff(rows) != 1)[0]+1):
                    estimate = levels[:, group].max(axis=1)
                    cost = float(np.mean((estimate-targets)**2))+.00005*abs(start-xs.start)-.0004*len(group)
                    if best is None or cost < best[0]:
                        best = (cost, start, group, palette)
    if best is None:
        raise InsufficientCalibration('No fixed row and palette agree with the visual estimates.')
    _, start, group, palette = best
    fitted = Rectangle(left=round(start/w*1000), right=box.right, top=round((ys.start+group[0])/h*1000),
                       bottom=round((ys.start+group[-1]+1)/h*1000))
    return fitted, palette


def calibrate(example: BarExample, clip: Clip) -> Meter:
    samples = {s.frame: s for s in clip.samples}
    readings = sorted(example.readings, key=lambda a: a.fill)
    if len(readings) < 3 or not example.absent or readings[-1].fill-readings[0].fill < .12:
        raise InsufficientCalibration('Need at least three readings, a change and an absent-HUD sample.')
    held = readings.pop(len(readings)//2)
    images = [samples[r.frame].decode() for r in readings]
    negatives = [samples[i].decode() for i in example.absent]
    marker = _marker(example, images, negatives)
    box, palette = _alignment(example.region, example.fill_hue, images, np.array([r.fill for r in readings]))
    h, w = images[0].shape[:2]
    meter = Meter(name=example.name, width=w, height=h, box=box, marker=marker, palette=palette)
    if any(marker.visible(frame) for frame in negatives):
        raise InsufficientCalibration('An absent-HUD frame activates the visibility test.')
    for item in [held, *readings]:
        measured = meter.inspect(samples[item.frame].decode(), (w, h)).level
        if measured is None or abs(item.fill-measured) > .14:
            raise InsufficientCalibration('Inconsistent meter estimate on a labelled frame.')
    return meter


def measure(clip: Clip, meter: Meter, cancel) -> Clip:
    """Rescore an existing recording. No screen capture and no action access."""
    rows = []
    history = None
    for sample in clip.samples:
        raise_if_cancel_requested(cancel)
        if not rows or rows[-1].segment != sample.segment:
            history = ResourceHistory(meter.min_loss)
        value = meter.inspect(sample.decode(), (meter.width, meter.height))
        loss = history.observe(sample.frame, sample.ms, value.level, obscured=value.obscured)
        rows.append(replace(sample, level=value.level, loss=loss, obscured=value.obscured))
    return replace(clip, samples=tuple(rows))
