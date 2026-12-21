"""Translation search and causal phase discrimination for short motion prefixes."""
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


def sequence(history, tempo):
    ms, last = history[-1]
    if ms-history[0][0] < 240*tempo-35:
        return None
    first, middle = (min(history, key=lambda x: abs(x[0]-target))
                     for target in (ms-240*tempo, ms-120*tempo))
    if not first[0] < middle[0] < ms:
        return None
    if max(abs(first[0]-ms+240*tempo), abs(middle[0]-ms+120*tempo)) > 40:
        return None
    delta = cv2.addWeighted(last, 1.5, first[1], -1.5, 128.)
    return cv2.merge([first[1], middle[1], last, delta])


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
