"""All-identity normalized prefix search. No input or visual model calls."""
from __future__ import annotations

from collections import defaultdict

import numpy as np

from .prefix_match import GRID, locate, motion_support


class PrefixBank:
    """Batch valid cross-correlations, sharing live transforms and per-shape local variances.

    Each historical channel is centered and the four channels jointly normalized.
    Only valid placements are compared, so a circular FFT never wraps an image
    edge into a match. Reductions are per template, not a top-K shortlist.
    """
    def __init__(self, templates):
        self.templates = tuple(templates)
        self.thresholds = np.array([p.threshold for p in templates], dtype=np.float32)
        self._subset_cache: tuple[tuple[int, ...], np.ndarray, tuple[tuple[int, int, int, int], ...], np.ndarray] | None = None
        if not self.templates:
            self.groups: list[tuple[int, int, int, int]] = []
            self.inv_order = np.empty(0, dtype=np.intp)
            return
        width, height = GRID
        grouped: dict[tuple[int, int], list[int]] = defaultdict(list)
        for index, prefix in enumerate(templates):
            grouped[(prefix.height, prefix.width)].append(index)
        order: list[int] = []
        self.groups = []
        pos = 0
        for (h, w), indices in grouped.items():
            order.extend(indices)
            self.groups.append((h, w, pos, pos + len(indices)))
            pos += len(indices)
        self.inv_order = np.argsort(order)
        kernels = np.zeros((len(templates), 4, height, width), np.float32)
        for new_index, orig_index in enumerate(order):
            prefix = templates[orig_index]
            h, w = prefix.height, prefix.width
            crop = prefix.array().transpose(2, 0, 1).astype(np.float32)
            crop -= crop.mean((1, 2), keepdims=True)
            energy = np.linalg.norm(crop)
            if energy:
                kernels[new_index, :, :h, :w] = crop / energy
            # A constant template has no discriminating signal and zero score.
        self.kernels_t = (
            np.fft.rfft2(kernels).conj().reshape(len(templates), 4, -1).transpose(2, 1, 0).copy()
        )

    def _normalize_candidates(self, candidates) -> tuple[int, ...]:
        total = len(self.templates)
        result: list[int] = []
        for idx in candidates:
            if isinstance(idx, bool) or not isinstance(idx, (int, np.integer)):
                raise TypeError(f'Template candidate index must be an integer, got {type(idx).__name__}.')
            value = int(idx)
            if not 0 <= value < total:
                raise IndexError(f'Template candidate index {value} out of range for {total} templates.')
            result.append(value)
        return tuple(result)

    def _subset_plan(self, unique_indices: tuple[int, ...]):
        cached = self._subset_cache
        if cached is not None and cached[0] == unique_indices:
            return cached[1], cached[2], cached[3]
        grouped: dict[tuple[int, int], list[int]] = defaultdict(list)
        for orig_index in unique_indices:
            prefix = self.templates[orig_index]
            grouped[(prefix.height, prefix.width)].append(orig_index)
        sub_order: list[int] = []
        sub_groups: list[tuple[int, int, int, int]] = []
        pos = 0
        for (h, w), indices in grouped.items():
            sub_order.extend(indices)
            sub_groups.append((h, w, pos, pos + len(indices)))
            pos += len(indices)
        kernel_cols = self.inv_order[sub_order]
        sub_kernels_t = np.ascontiguousarray(self.kernels_t[:, :, kernel_cols])
        pos_in_unique = np.searchsorted(unique_indices, sub_order)
        sub_inv_order = np.argsort(pos_in_unique)
        plan = (unique_indices, sub_kernels_t, tuple(sub_groups), sub_inv_order)
        self._subset_cache = plan
        return plan[1], plan[2], plan[3]

    def _correlate(self, views, kernels_t, groups, inv_order):
        width, height = GRID
        images = np.array(views, np.float32).transpose(0, 3, 1, 2) - 128.0
        n_views, n_templates = len(images), kernels_t.shape[2]
        spectra = np.fft.rfft2(images).reshape(n_views, 4, -1).transpose(2, 0, 1)
        corr = (spectra @ kernels_t).transpose(1, 2, 0).reshape(n_views, n_templates, height, width // 2 + 1)
        dots = np.fft.irfft2(corr, s=(height, width))
        sq = (images * images).sum(1, dtype=np.float64)
        planes = np.concatenate([images.astype(np.float64), sq[:, None]], axis=1)
        integral = np.zeros((n_views, 5, height + 1, width + 1), np.float64)
        np.cumsum(planes, axis=2, out=integral[:, :, 1:, 1:])
        np.cumsum(integral[:, :, 1:, 1:], axis=3, out=integral[:, :, 1:, 1:])
        scores = np.empty((n_views, n_templates), np.float32)
        for h, w, start, end in groups:
            hh, ww = height - h + 1, width - w + 1
            sums = (
                integral[:, :, h:, w:]
                - integral[:, :, :hh, w:]
                - integral[:, :, h:, :ww]
                + integral[:, :, :hh, :ww]
            )
            variance = sums[:, 4] - (sums[:, :4] * sums[:, :4]).sum(1) / (h * w)
            inv_std = (1.0 / np.sqrt(np.maximum(variance, 1.0))).astype(np.float32)
            sl = dots[:, start:end, :hh, :ww]
            sl *= inv_std[:, None]
            scores[:, start:end] = sl.max(axis=(2, 3))
        return scores[:, inv_order]

    def search(self, views, candidates=None):
        """Return the highest normalized score at each tempo for every requested prefix."""
        if candidates is None:
            if not views or not self.templates:
                return np.empty((len(views), len(self.templates)), dtype=np.float32)
            return self._correlate(views, self.kernels_t, self.groups, self.inv_order)
        requested = self._normalize_candidates(candidates)
        if not views or not requested:
            return np.empty((len(views), len(requested)), dtype=np.float32)
        unique = tuple(sorted(set(requested)))
        if len(unique) == len(self.templates):
            scores = self._correlate(views, self.kernels_t, self.groups, self.inv_order)
        else:
            sub_kernels_t, sub_groups, sub_inv_order = self._subset_plan(unique)
            scores = self._correlate(views, sub_kernels_t, sub_groups, sub_inv_order)
        if requested == unique:
            return scores
        remap = np.searchsorted(unique, requested)
        return scores[:, remap]

    def proposals(self, views, counts, candidates=None):
        """Verify exact pose order and location for every possible match."""
        # Conservative tolerance for the float32 transform. The spatial check
        # uses the original learned threshold without tolerance.
        if candidates is None:
            if not views or not self.templates:
                return
            selected = None
            scores = self.search(views)
            thresholds = self.thresholds
        else:
            selected = tuple(sorted(set(self._normalize_candidates(candidates))))
            skipped = len(self.templates) - len(selected)
            if views and skipped:
                counts['not_evaluated'] += skipped
            if not views or not selected:
                return
            if len(selected) == len(self.templates):
                selected = None
                scores = self.search(views)
                thresholds = self.thresholds
            else:
                scores = self.search(views, candidates=selected)
                thresholds = self.thresholds[list(selected)]
        for i, col in np.argwhere(scores >= thresholds - 1.e-4):
            i = int(i)
            j = int(col) if selected is None else selected[int(col)]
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
