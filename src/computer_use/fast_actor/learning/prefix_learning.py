"""Extract motion-prefix templates from reviewed strikes without leaking calibration logic."""
from __future__ import annotations

from collections import deque

import numpy as np

from ...realtime.move_clock import Prefix
from ...realtime.prefix_match import GRID, TEMPOS, feature, sequence, similarity


def prefix_from(clip, note, windup, contact, digest, features, *, contact_ms=None):
    target_ms = contact.ms if contact_ms is None else contact_ms
    lead = target_ms - windup.ms
    if not 80 <= lead <= 2000 or windup.segment != contact.segment:
        return None, 'discontinuous_or_outside_horizon'
    if not features:
        history = deque(maxlen=48)
        prev = None
        for sample in clip.samples:
            if prev and (prev.segment != sample.segment or sample.ms - prev.ms > 100):
                history.clear()
            prev = sample
            history.append((sample.ms, feature(sample.decode())))
            features[sample.frame] = {t: sequence(history, t) for t in TEMPOS}
    view = features[windup.frame][1.]
    if view is None:
        return None, 'missing_preceding_frames'
    crop = view[note.box.slice(GRID[::-1])]
    height, width = crop.shape[:2]
    if min(height, width) < 4 or np.std(crop[:, :, 3]) < 4.:
        return None, 'insufficient_motion'
    # Hard negatives in the same sequence exclude the labelled attack. They are
    # calibration data only. No part of this sequence validates the new template.
    negatives = [
        similarity(candidate, crop)
        for s in clip.samples
        if s.ms < windup.ms - 240 or s.ms > target_ms + 150
        for candidate in features[s.frame].values()
        if candidate is not None
    ]
    # Short clips may lack neutral footage. Also challenge the prefix with
    # temporally scrambled poses, where no true preparation exists.
    for candidate in features[windup.frame].values():
        if candidate is not None:
            reverse = candidate[:, :, [2, 1, 0, 3]].copy()
            reverse[:, :, 3] = 255 - reverse[:, :, 3]
            negatives.append(similarity(reverse, crop))
    if len(negatives) < 6:
        return None, 'insufficient_context'
    # Max over translations has a different null distribution at each crop size.
    # Explore the extreme tail in observation-only mode. An independently
    # confirmed match sets the execution threshold on this exact prefix.
    threshold = max(1.e-6, float(np.quantile(negatives, .999)))
    if threshold >= 1.:
        return None, 'ambiguous_background'
    return Prefix(
        source=f'{digest}:motion:{windup.frame}:{contact.frame}',
        width=width,
        height=height,
        lead_ms=lead,
        threshold=threshold,
        features=crop.tobytes().hex(),
    ), None
