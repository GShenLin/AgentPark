"""Recognize possible passage revisits across viewpoints. No coordinate or control output."""
from collections import deque
from itertools import permutations

import numpy as np

from .route_memory import view_signature


# Four views give 24 alternative orderings for a unique chronological match.
_ORDER = np.arange(4)
_OTHER = np.array(list(permutations(_ORDER))[1:])


class PassageSequence:
    def __init__(self):
        self.samples = deque(maxlen=64)

    def observe(self, frame: int, gray: np.ndarray) -> tuple[int, int] | None:
        """Compare an ordered run to disjoint older runs, leaving an intervening view."""
        signature = view_signature(gray)
        if not signature.any():
            self.samples.clear()
            return None
        self.samples.append((frame, signature))
        n = len(_ORDER)
        if len(self.samples) < 2*n + 2:
            return None
        frames, features = zip(*self.samples)
        vectors = np.stack(features).reshape(len(frames), -1)
        scores = vectors[-n:] @ vectors[:-n-1].T
        runs = np.lib.stride_tricks.sliding_window_view(scores, n, axis=1)
        start = int(runs.trace(axis1=0, axis2=2).argmax())
        candidate = scores[:, start:start+n]
        # Every paired view must outrank every unrelated historical view.
        outside = np.concatenate((scores[:, :start], scores[:, start+n:]), axis=1)
        if np.any(candidate.diagonal() <= outside.max(axis=1)):
            return None
        if candidate.trace() <= candidate[_ORDER, _OTHER].sum(axis=1).max():
            return None
        # Require distributed structural agreement across the sequence. A fixed
        # HUD strip, even with changing text, cannot establish a passage match.
        support = (np.stack(features[-n:]) * np.stack(features[start:start+n])).sum(1).mean(0)
        h, w = support.shape
        quadrants = support.reshape(2, h//2, 2, w//2).sum(axis=(1, 3))
        if np.count_nonzero(quadrants > .05) < 3:
            return None
        return frames[start], frames[start+n-1]
