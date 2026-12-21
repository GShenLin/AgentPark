"""Isolated damage replay. Reads only local, time-indexed visual descriptors on stdin."""
from __future__ import annotations

import json
import sys

import numpy as np

# Each subject sample is two independently sized crops, downsampled to 10x10.
# A prototype contains three poses at distinct times, ending before impact.
# Component weights emphasize inter-frame motion dynamics over static background.
_DESCRIPTOR_WEIGHTS = np.array([0.55, 0.55, 0.75, 1.0, 1.0], dtype=np.float32)[:, None, None, None]
_DESCRIPTOR_SCALE = float(np.linalg.norm(_DESCRIPTOR_WEIGHTS))


def descriptor(poses):
    x = np.frombuffer(poses, np.uint8).reshape(3, 2, 10, 10).astype(np.float32)
    x -= x.mean(axis=(2, 3), keepdims=True)
    d01 = x[1] - x[0]
    d12 = x[2] - x[1]
    parts = np.concatenate([x, d01[None, ...], d12[None, ...]], axis=0)
    parts /= np.maximum(np.linalg.norm(parts, axis=(2, 3), keepdims=True), 1.)
    parts *= _DESCRIPTOR_WEIGHTS / _DESCRIPTOR_SCALE
    return parts.transpose(1, 0, 2, 3).reshape(2, -1)


def variants(poses):
    data = np.frombuffer(poses, np.uint8).reshape(3, 2, 10, 10)
    return np.vstack((descriptor(poses), descriptor(data[:, :, :, ::-1].tobytes())))


def triplet(history, span):
    end = history[-1][0]
    a, b = [min(history, key=lambda pair: abs(pair[0]-t)) for t in (end-span, end-span/2)]
    if (not a[0] < b[0] < end or abs(end-a[0]-span) > .28*span
            or abs(end-b[0]-span/2) > .24*span):
        return None
    return a[1]+b[1]+history[-1][1]


def fit(event, *, earliest=0):
    # Loss timestamps are weak labels. They never authorize input or count as successful blocks.
    at = event['at_ms']
    histories, windows = {}, []
    for ms, frame, points in event['samples']:
        if ms >= at:
            continue
        for subject, poses in points:
            history = histories.setdefault(subject, [])
            if history and ms-history[-1][0] > 130:
                history.clear()
            history.append((ms, bytes.fromhex(poses)))
            for span in (120, 200, 280):
                raw = triplet(history, span)
                if raw is not None:
                    windows.append((ms, frame, subject, span, raw))
    result = dict(frame=event['frame'], at_ms=at, tested=0, passes=0, candidates=[])
    if not windows:
        return result
    # Replay every possible anchor against the full pre-contact sequence. Compare
    # alternative start times, zoom levels, horizontal views and playback speeds.
    matrix = np.stack([descriptor(w[-1]) for w in windows])
    times = np.array([w[0] for w in windows])
    best = {}
    for ms, frame, subject, span, raw in windows:
        if ms < earliest or not 110 <= at-ms <= 1050:
            continue
        previous = times < ms-span
        if previous.sum() < 4:
            continue
        templates = variants(raw)
        scores = (matrix @ templates.T).max(axis=(1, 2))
        background = float(scores[previous].max())
        same = [i for i, w in enumerate(windows) if w[2] == subject and w[0] == ms and w[3] != span]
        if not same:
            continue
        # Positive perturbations are never counted as independent live examples.
        robustness = float(np.median(scores[same]))
        shifted = [i for i, w in enumerate(windows)
                   if w[2] == subject and 15 <= abs(w[0] - ms) <= 65]
        live_robust = float(np.median(scores[shifted])) if shifted else robustness
        result['tested'] += 1
        result['passes'] += int(templates.shape[0])*len(same)
        margin = robustness-background
        if margin <= 0 or not 0 < robustness <= 1.00001:
            continue
        # Calibrate above background without overfitting to exact-frame self-similarity.
        effective_pos = min(robustness, max(background + 0.04, live_robust))
        threshold = background + min(0.18, max(0.03, 0.35 * (effective_pos - background)))
        threshold = min(1., min(robustness - 0.005, max(0.001, threshold)))
        lead = at-ms
        quality = margin*min(1., lead/span)
        if subject not in best or quality > best[subject][0]:
            best[subject] = (quality, dict(subject=subject, anchor=frame, lead_ms=lead, span_ms=span,
                poses=raw.hex(), threshold=threshold, margin=round(margin, 5)))
    result['candidates'] = [v for _, v in sorted(best.values(), key=lambda pair: -pair[0])]
    return result


def propose_timing(evidence, candidates):
    """Counterfactual timing on a measured drop. This does not infer invulnerability frames."""
    plan = evidence['response']
    lead = evidence['press_lead_ms']
    release = evidence['release_lead_ms']
    if plan is None:
        finding, test = 'no_response_plan', 'identify_response'
    elif evidence['overlap']:
        finding, test = 'shared_or_confounded', 'isolate_control'
    elif evidence['missing_companion']:
        finding, test = 'incomplete_chord', 'complete_chord'
    elif lead is None:
        finding, test = 'no_press', 'first_trial'
    elif lead <= 0:
        finding, test = 'late', 'advance'
    elif release is not None and release > 0:
        finding, test = 'released_early', 'delay'
    else:
        finding, test = 'overlap_with_drop', 'vary_lead'

    # Keep the strongest separable pre-contact phase that leaves time for
    # capture and delivery. If none is actionable, record the missing evidence.
    ready = evidence['reaction_ms'] + (plan['latest_ms'] if plan else 0)
    anchor = next((v for v in candidates if v['lead_ms'] >= ready), None)
    visible = anchor or (candidates[0] if candidates else None)
    horizon = visible['lead_ms'] if visible else None
    requested = offset = None
    if plan:
        low, high = plan['latest_ms'], plan['earliest_ms']
        if not visible:
            test = 'require_visual_cue'
        elif not anchor:
            test = 'require_earlier_cue'
        else:
            high = min(high, horizon-evidence['reaction_ms'])
            # Covering the measured instant is one testable starting hypothesis.
            # An earlier wind-up may be required even for actions with a short hold.
            if low <= plan['hold_ms']:
                high = min(high, plan['hold_ms'])
            if finding == 'released_early':
                high = min(high, lead-1)
            if finding == 'late':
                low = max(low, lead+1)
            if low > high:
                test = 'change_response'
            elif finding == 'overlap_with_drop':
                # Bisect the larger untested interval. A held input that coincides
                # with the loss does not establish the hitbox or a failed dodge.
                alternatives = [x for x in (low, high) if x != lead and x != evidence['previous_request_ms']]
                if alternatives:
                    edge = max(alternatives, key=lambda x: abs(x-lead))
                    midpoint = min(high, max(low, round((edge+lead)/2)))
                    requested = edge if midpoint in (lead, evidence['previous_request_ms']) else midpoint
                else:
                    test = 'change_response'
            else:
                requested = round((low+high)/2)
            if requested is not None:
                offset = horizon-requested
    return dict(evidence=evidence, finding=finding, next_test=test, target_lead_ms=requested,
                anchor_frame=visible['anchor'] if visible else None, observed_horizon_ms=horizon,
                after_anchor_ms=offset)


def study(event):
    result = fit(event)
    result['timing'] = propose_timing(event['intervention'], result['candidates'])
    return result


if __name__ == '__main__':
    json.dump([study(event) for event in json.load(sys.stdin)], sys.stdout, allow_nan=False)
