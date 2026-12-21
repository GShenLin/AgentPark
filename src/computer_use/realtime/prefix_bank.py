"""All-identity normalized prefix search. No input or visual model calls."""
from __future__ import annotations

import cv2
import numpy as np

from .prefix_match import GRID, locate, motion_support


class PrefixBank:
    """Batch valid cross-correlations, sharing live transforms and local variances.

    Each historical channel is centered and the four channels jointly normalized.
    Only valid placements are compared, so a circular FFT never wraps an image
    edge into a match. Reductions are per template, not a top-K shortlist.
    """
    def __init__(self, templates):
        self.templates = tuple(templates)
        self.thresholds = np.array([p.threshold for p in templates])
        if not self.templates:
            return
        width, height = GRID
        kernels = np.zeros((len(templates), 4, height, width), np.float32)
        valid = np.arange(height*width).reshape(height, width)
        corners = np.arange((height+1)*(width+1)).reshape(height+1, width+1)
        destinations, sizes, areas, indices = [], [], [], []
        for number, prefix in enumerate(templates):
            h, w = prefix.height, prefix.width
            crop = prefix.array().transpose(2, 0, 1).astype(np.float32)
            crop -= crop.mean((1, 2), keepdims=True)
            energy = np.linalg.norm(crop)
            if energy:
                kernels[number, :, :h, :w] = crop/energy
            # A constant template has no discriminating signal and zero score.
            window = np.s_[:height-h+1, :width-w+1]
            origins = corners[window].ravel()
            bottom = origins+(width+1)*h
            indices.append(np.stack([origins, bottom+w, origins+w, bottom]))
            areas.append(np.full(len(origins), h*w, np.float32))
            sizes.append(len(origins))
            destinations.append(number*height*width+valid[window].ravel())
        self.areas = np.concatenate(areas)
        self.starts = np.cumsum([0, *sizes[:-1]])
        self.indices = np.hstack(indices)
        self.destinations = np.concatenate(destinations)
        self.kernels = np.fft.rfft2(kernels).conj().transpose(1, 0, 2, 3).copy()

    def _sum(self, channel):
        integral = cv2.integral(channel, sdepth=cv2.CV_64F).ravel()
        tl, br, tr, bl = self.indices
        return integral[tl] + integral[br] - integral[tr] - integral[bl]

    def search(self, views):
        """Return the highest normalized score at each tempo for every prefix."""
        if not views or not self.templates:
            return np.empty((len(views), len(self.templates)))
        images = np.array(views, np.float32).transpose(0, 3, 1, 2).copy()-128
        spectra = np.fft.rfft2(images)
        corr = spectra[:, 0, None]*self.kernels[0]
        for channel in (1, 2, 3):
            corr += spectra[:, channel, None]*self.kernels[channel]
        dots = np.fft.irfft2(corr).reshape(len(images), -1)
        scores = []
        for image, dot in zip(images, dots):
            variance = self._sum((image*image).sum(0))
            variance -= sum(self._sum(plane)**2 for plane in image)/self.areas
            values = dot[self.destinations]/np.sqrt(np.maximum(variance, 1.))
            scores.append(np.maximum.reduceat(values, self.starts))
        return np.stack(scores)

    def proposals(self, views, counts):
        """Verify exact pose order and location for every possible match."""
        # Conservative tolerance for the float32 transform. The spatial check
        # uses the original learned threshold without tolerance.
        for i, j in np.argwhere(self.search(views) >= self.thresholds-1.e-4):
            prefix = self.templates[j]
            template = prefix.array()
            found = locate(views[i], template, prefix.threshold)
            if found is None:
                continue
            score, x, y, patch = found
            # Reject static/near-static patches (e.g. defeat screens or idle background)
            # where normalized cross-correlation amplifies sensor or compression noise.
            if float(np.std(patch[:, :, 3])) < 4.:
                counts['low_motion'] += 1
                continue
            support = motion_support(patch, template)
            if not support:
                counts['unordered'] += 1
                continue
            counts['ordered'] += 1
            region = tuple(round(1000*v/d) for v, d in zip(
                (x, y, x+prefix.width, y+prefix.height), GRID*2))
            yield i, j, score, region, support
