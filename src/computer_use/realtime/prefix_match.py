"""Translation search and causal phase discrimination for short motion prefixes."""
from functools import lru_cache
import math

import cv2
import numpy as np

GRID = (48, 28)
# Speed ratios map a historical movement to a shorter or longer live prefix.
TEMPOS = (.75, 1., 1.25)


def feature(bgr):
    # Local contrast suppresses scene illumination. Discard source pixels.
    small = cv2.resize(bgr, GRID, interpolation=cv2.INTER_AREA)
    gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
    return cv2.addWeighted(gray, 2., cv2.GaussianBlur(gray, (5, 5), 0), -2., 128.)


def sequence_samples(history, tempo):
    """Select the causal (first, middle, last) history frames for a tempo, or None."""
    if len(history) < 3:
        return None
    ms, last = history[-1]
    if ms-history[0][0] < 240*tempo-35:
        return None
    first, middle = (min(history, key=lambda x: abs(x[0]-target))
                     for target in (ms-240*tempo, ms-120*tempo))
    if not first[0] < middle[0] < ms:
        return None
    if max(abs(first[0]-ms+240*tempo), abs(middle[0]-ms+120*tempo)) > 40:
        return None
    return first[1], middle[1], last


def sequence(history, tempo):
    samples = sequence_samples(history, tempo)
    if samples is None:
        return None
    first, middle, last = samples
    delta = cv2.addWeighted(last, 1.5, first, -1.5, 128.)
    return cv2.merge([first, middle, last, delta])


def locate(view, template, minimum=None):
    """Use the same spatial alignment for the poses and movement."""
    _, score, _, (x, y) = cv2.minMaxLoc(cv2.matchTemplate(view, template, cv2.TM_CCOEFF_NORMED))
    if minimum is not None and score < minimum:
        return None
    h, w = template.shape[:2]
    patch = view[y:y+h, x:x+w]
    # A fast upper bound skips correlation work for non-candidates at runtime.
    for channel in (2, 3):
        u = patch[:, :, channel].astype(np.float32)
        v = template[:, :, channel].astype(np.float32)
        u -= u.mean()
        v -= v.mean()
        norm = float(np.linalg.norm(u)*np.linalg.norm(v))
        score = min(score, float((u*v).sum())/norm if norm else 0.)
        if minimum is not None and score < minimum:
            return None
    return score, x, y, patch


def similarity(view, template):
    # Include time-scrambled examples in calibration even when the live
    # temporal discriminator below would reject them.
    return locate(view, template)[0]


def motion_support(patch, template):
    """Each observed pose must prefer its corresponding phase over alternatives.

    Correlation with the last pose plus a similar net displacement is insufficient
    when the middle pose is missing or the two sub-movements point opposite ways.
    """
    def normalized(data):
        poses = data[:, :, :3].reshape(-1, 3).T.astype(np.float32)
        values = np.concatenate([poses, np.diff(poses, axis=0)])
        values -= values.mean(axis=1, keepdims=True)
        return values / np.maximum(np.linalg.norm(values, axis=1, keepdims=True), 1.e-6)

    live, ref = normalized(patch), normalized(template)
    scores = live[:3] @ ref[:3].T
    matched = np.diag(scores).copy()
    np.fill_diagonal(scores, 0.)
    if not (matched > scores.max(axis=1)).all():
        return 0.
    return max(0., float((live[3:]*ref[3:]).sum(axis=1).min()))


@lru_cache(maxsize=8)
def _hanning_window(vh: int, vw: int) -> np.ndarray:
    return cv2.createHanningWindow((vw, vh), cv2.CV_32F)


def _robust_windowed(plane: np.ndarray, hann: np.ndarray) -> np.ndarray:
    """Suppress border wrap-around and spatially localized contrast outliers before phase correlation."""
    med = float(np.median(plane))
    delta = plane - med
    mad = float(np.median(np.abs(delta))) * 1.4826
    scale = mad if mad > 1.e-3 else max(1., float(np.std(delta, dtype=np.float64)))
    return (np.tanh(delta / scale) * hann).astype(np.float32)


def _rigid_shift_candidates(a: np.ndarray, b: np.ndarray) -> list[tuple[float, float]]:
    """Propose whole-frame rigid shifts from raw and robust Hann-windowed phase correlation."""
    (dx0, dy0), _ = cv2.phaseCorrelate(a, b)
    cands: list[tuple[float, float]] = [(dx0, dy0)]
    vh, vw = a.shape
    if vh >= 2 and vw >= 2:
        hann = _hanning_window(vh, vw)
        (dx1, dy1), _ = cv2.phaseCorrelate(_robust_windowed(a, hann), _robust_windowed(b, hann))
        if not (
            math.isfinite(dx0) and math.isfinite(dy0) and math.isfinite(dx1) and math.isfinite(dy1)
            and abs(dx1 - dx0) <= 1.e-4 and abs(dy1 - dy0) <= 1.e-4
        ):
            cands.append((dx1, dy1))
    return cands


def _exterior_aligned(a_out: np.ndarray, b_out: np.ndarray, warped_out: np.ndarray) -> bool | None:
    """Return True when the rigid warp genuinely explains exterior motion, or None if non-finite."""
    out_raw = float(np.mean((b_out - a_out) ** 2, dtype=np.float64))
    out_res = float(np.mean((b_out - warped_out) ** 2, dtype=np.float64))
    if not (math.isfinite(out_raw) and math.isfinite(out_res)):
        return None
    if out_raw <= 1.e-6 or out_res >= .85 * out_raw:
        return False
    u = warped_out.astype(np.float64) - float(np.mean(warped_out, dtype=np.float64))
    v = b_out.astype(np.float64) - float(np.mean(b_out, dtype=np.float64))
    a0 = a_out.astype(np.float64) - float(np.mean(a_out, dtype=np.float64))
    norm_u = float(np.linalg.norm(u))
    norm_v = float(np.linalg.norm(v))
    if not (math.isfinite(norm_u) and math.isfinite(norm_v)):
        return None
    if norm_u <= 1.e-6 or norm_v <= 1.e-6:
        return False
    dot_uv = float((u * v).sum())
    corr_warp = dot_uv / (norm_u * norm_v)
    norm_a = float(np.linalg.norm(a0))
    if not math.isfinite(norm_a):
        return None
    corr_raw = float((a0 * v).sum()) / (norm_a * norm_v) if norm_a > 1.e-6 else 0.
    if not (math.isfinite(corr_warp) and math.isfinite(corr_raw)):
        return None
    # Guard against bilinear smoothing shrinking warped variance on uncorrelated noise:
    # restoring u to norm_a must still reduce centered energy by at least 15%,
    # and warped correlation must clear the 3-sigma null sampling floor 3/sqrt(N).
    if norm_a > 1.e-6 and norm_u < norm_a:
        raw_centered = norm_a * norm_a + norm_v * norm_v - 2. * corr_raw * norm_a * norm_v
        eq_res = norm_a * norm_a + norm_v * norm_v - 2. * corr_warp * norm_a * norm_v
        if eq_res >= .85 * raw_centered:
            return False
    floor = 3. / math.sqrt(a_out.size) if a_out.size > 0 else 0.
    return corr_warp > max(floor, corr_raw)


def _submotion_alignment(diff: np.ndarray, baseline: np.ndarray, ref_diff: np.ndarray) -> float | None:
    """Correlation of `diff` with `ref_diff` normalized by `baseline` and `ref_diff` energy."""
    u = diff.astype(np.float64) - float(np.mean(diff, dtype=np.float64))
    b0 = baseline.astype(np.float64) - float(np.mean(baseline, dtype=np.float64))
    r0 = ref_diff.astype(np.float64) - float(np.mean(ref_diff, dtype=np.float64))
    denom = float(np.linalg.norm(b0) * np.linalg.norm(r0))
    if not math.isfinite(denom):
        return None
    if denom <= 1.e-6:
        return 0.
    value = float((u * r0).sum()) / denom
    return value if math.isfinite(value) else None


def _evaluate_shift(
    a: np.ndarray,
    b: np.ndarray,
    dx: float,
    dy: float,
    xx: np.ndarray,
    yy: np.ndarray,
    patch_mask: np.ndarray,
    ext_mask: np.ndarray,
    bounds: tuple[int, int, int, int],
    ext_area: int,
    min_patch_px: int,
    min_ext_px: int,
    ref_diff: np.ndarray | None,
) -> tuple[bool, float, float, float | None] | None:
    """Verify one candidate rigid shift on exact geometric overlap; return None if invalid/non-finite."""
    if not (math.isfinite(dx) and math.isfinite(dy)):
        return None
    vh, vw = a.shape
    x0, y0, x1, y1 = bounds
    sx, sy = xx - dx, yy - dy
    # Exact 2x2 bilinear in-bounds support: never scores replicated or out-of-FOV pixels.
    src_in = (sx >= 0.) & (sx <= vw - 1.) & (sy >= 0.) & (sy <= vh - 1.)
    p_valid = patch_mask & src_in
    if int(p_valid.sum()) < min_patch_px:
        return None
    warped = cv2.warpAffine(
        a,
        np.float32([[1., 0., dx], [0., 1., dy]]),
        (vw, vh),
        flags=cv2.INTER_LINEAR,
        borderMode=cv2.BORDER_CONSTANT,
        borderValue=0.,
    )
    raw_valid = b[p_valid] - a[p_valid]
    res_valid = b[p_valid] - warped[p_valid]
    p_raw = float(np.mean(raw_valid ** 2, dtype=np.float64))
    p_res = float(np.mean(res_valid ** 2, dtype=np.float64))
    if not (math.isfinite(p_raw) and math.isfinite(p_res)):
        return None
    if p_raw <= 1.e-6:
        return True, 0., 0., (0. if ref_diff is not None else None)
    ratio = p_res / p_raw
    if not math.isfinite(ratio):
        return None
    exterior_explained = True
    fit_metric = ratio
    if ext_area > 0:
        # Exclude exterior destinations whose bilinear source reads inside the patch
        # so a target moving out of the patch cannot impersonate exterior camera motion.
        src_in_patch = (sx > x0 - 1.) & (sx < x1) & (sy > y0 - 1.) & (sy < y1)
        e_valid = ext_mask & src_in & (~src_in_patch)
        if int(e_valid.sum()) < min_ext_px:
            if ext_area >= 64:
                return None
        else:
            a_out, b_out, w_out = a[e_valid], b[e_valid], warped[e_valid]
            if not np.isfinite(w_out).all():
                return None
            e_var = max(float(np.var(a_out, dtype=np.float64)), float(np.var(b_out, dtype=np.float64)))
            e_raw = float(np.mean((b_out - a_out) ** 2, dtype=np.float64))
            if not (math.isfinite(e_var) and math.isfinite(e_raw)):
                return None
            if e_var > 1.e-6:
                if e_raw <= 1.e-6:
                    exterior_explained = False
                else:
                    aligned = _exterior_aligned(a_out, b_out, w_out)
                    if aligned is None:
                        return None
                    exterior_explained = aligned
                    if aligned:
                        e_res = float(np.mean((b_out - w_out) ** 2, dtype=np.float64))
                        fit_metric = e_res / e_raw
    sup_val: float | None = None
    if ref_diff is not None:
        ref_valid = ref_diff[p_valid[y0:y1, x0:x1]]
        diff_src = res_valid if exterior_explained else raw_valid
        sup_val = _submotion_alignment(diff_src, raw_valid, ref_valid)
        if sup_val is None:
            return None
    return exterior_explained, fit_metric, (ratio if exterior_explained else 1.), sup_val


def local_motion_evidence(
    view, x: int, y: int, width: int, height: int, template=None,
) -> tuple[float | None, float | None]:
    """Measure non-global patch energy residual and (optionally) non-global template submotion support."""
    if view is None or getattr(view, 'ndim', 0) != 3 or view.shape[2] < 3 or width <= 0 or height <= 0:
        return None, None
    vh, vw = view.shape[:2]
    if x < 0 or y < 0 or x + width > vw or y + height > vh:
        return None, None
    ref_diffs = None
    if template is not None:
        if getattr(template, 'ndim', 0) != 3 or template.shape[:2] != (height, width) or template.shape[2] < 3:
            return None, None
        t = [template[:, :, c].astype(np.float32) for c in range(3)]
        if not all(np.isfinite(plane).all() for plane in t):
            return None, None
        ref_diffs = (t[1] - t[0], t[2] - t[1])
    x0, y0, x1, y1 = x, y, x + width, y + height
    g = [view[:, :, c].astype(np.float32) for c in range(3)]
    if not all(np.isfinite(frame).all() for frame in g):
        return None, None
    yy, xx = np.mgrid[:vh, :vw]
    patch_mask = np.zeros((vh, vw), dtype=bool)
    patch_mask[y0:y1, x0:x1] = True
    ext_mask = ~patch_mask
    ext_area = int(ext_mask.sum())
    patch_area = width * height
    min_patch_px = min(patch_area, max(4, (patch_area + 1) // 2))
    min_ext_px = min(ext_area, max(4, (ext_area + 3) // 4)) if ext_area > 0 else 0
    bounds = (x0, y0, x1, y1)
    ratios, supports = [], []
    for step_idx, (a, b) in enumerate(((g[0], g[1]), (g[1], g[2]))):
        whole_patch_raw = float(np.mean((b[patch_mask] - a[patch_mask]) ** 2, dtype=np.float64))
        if not math.isfinite(whole_patch_raw):
            return None, None
        if whole_patch_raw <= 1.e-6:
            ratios.append(0.)
            if ref_diffs is not None:
                supports.append(0.)
            continue
        if ext_area > 0:
            a_all, b_all = a[ext_mask], b[ext_mask]
            raw_all = float(np.mean((b_all - a_all) ** 2, dtype=np.float64))
            var_all = max(float(np.var(a_all, dtype=np.float64)), float(np.var(b_all, dtype=np.float64)))
            if not (math.isfinite(raw_all) and math.isfinite(var_all)):
                return None, None
            if var_all > 1.e-6 and raw_all <= 1.e-6:
                ratios.append(1.)
                if ref_diffs is not None:
                    raw_diff = b[y0:y1, x0:x1] - a[y0:y1, x0:x1]
                    sup_val = _submotion_alignment(raw_diff, raw_diff, ref_diffs[step_idx])
                    if sup_val is None:
                        return None, None
                    supports.append(sup_val)
                continue
        ref_diff = ref_diffs[step_idx] if ref_diffs is not None else None
        best_aligned: tuple[float, float, float | None] | None = None
        fallback_unaligned: tuple[float, float | None] | None = None
        for dx, dy in _rigid_shift_candidates(a, b):
            evaluated = _evaluate_shift(
                a, b, dx, dy, xx, yy, patch_mask, ext_mask, bounds, ext_area, min_patch_px, min_ext_px, ref_diff,
            )
            if evaluated is None:
                continue
            ext_ok, fit_metric, ratio_val, sup_val = evaluated
            if ext_ok:
                if best_aligned is None or fit_metric < best_aligned[0]:
                    best_aligned = (fit_metric, ratio_val, sup_val)
            elif fallback_unaligned is None:
                fallback_unaligned = (ratio_val, sup_val)
        if best_aligned is not None:
            ratios.append(best_aligned[1])
            if ref_diffs is not None:
                supports.append(best_aligned[2])
        elif fallback_unaligned is not None:
            ratios.append(fallback_unaligned[0])
            if ref_diffs is not None:
                supports.append(fallback_unaligned[1])
        else:
            return None, None
    return min(ratios), (min(supports) if ref_diffs is not None else None)


def local_motion_residual(view, x: int, y: int, width: int, height: int) -> float | None:
    """Fraction of patch submotion energy remaining after compensating whole-frame rigid shift."""
    return local_motion_evidence(view, x, y, width, height)[0]
