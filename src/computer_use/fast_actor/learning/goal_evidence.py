"""Strict raster image decoding and clock-aware evidence extraction for goal verification."""
from __future__ import annotations

import base64
import binascii
from hashlib import sha256
from typing import Any, Literal

import cv2
import numpy as np

from .goal_contracts import CaptureStage, EvidenceSource, EvidenceValidationError, GoalEvidenceBundle

_KNOWN_CAPTURE_STAGES = frozenset({
    'post_release_refresh',
    'session_final_frame',
    'pre_control_observation',
    'mid_run_observation',
    'post_action_observation',
    'episode_sample',
})


def _check_magic_header(decoded: bytes, mime_type: str, label: str) -> None:
    mime = mime_type.lower().strip()
    if mime in ('image/jpeg', 'image/jpg'):
        if not decoded.startswith(b'\xff\xd8\xff'):
            raise EvidenceValidationError(f'{label}: payload does not start with a valid JPEG header.')
    elif mime == 'image/png':
        if not decoded.startswith(b'\x89PNG\r\n\x1a\n'):
            raise EvidenceValidationError(f'{label}: payload does not start with a valid PNG header.')
    elif mime == 'image/webp':
        if not (len(decoded) >= 12 and decoded[:4] == b'RIFF' and decoded[8:12] == b'WEBP'):
            raise EvidenceValidationError(f'{label}: payload does not start with a valid WEBP header.')


def decode_raster_bytes(raw_bytes: bytes, *, mime_type: str, label: str) -> tuple[bytes, tuple[int, int]]:
    if not isinstance(raw_bytes, (bytes, bytearray)) or len(raw_bytes) == 0:
        raise EvidenceValidationError(f'{label}: image bytes are empty or invalid.')
    decoded = bytes(raw_bytes)
    _check_magic_header(decoded, mime_type, label)
    arr = np.frombuffer(decoded, dtype=np.uint8)
    img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if img is None or img.ndim != 3 or img.shape[0] <= 0 or img.shape[1] <= 0:
        raise EvidenceValidationError(f'{label}: bytes failed raster image decode.')
    return decoded, (int(img.shape[1]), int(img.shape[0]))


def decode_b64_image(raw_b64: Any, *, mime_type: str, label: str) -> tuple[bytes, str, tuple[int, int]]:
    if not isinstance(raw_b64, str):
        raise EvidenceValidationError(f'{label}: base64_image must be a string, got {type(raw_b64).__name__}.')
    cleaned = raw_b64.strip()
    if not cleaned:
        raise EvidenceValidationError(f'{label}: base64_image is empty.')
    try:
        decoded = base64.b64decode(cleaned, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise EvidenceValidationError(f'{label}: invalid base64 encoding ({exc}).') from exc
    verified_bytes, size = decode_raster_bytes(decoded, mime_type=mime_type, label=label)
    return verified_bytes, cleaned, size


def _nonneg_int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _clean_str(value: Any) -> str | None:
    if isinstance(value, str):
        cleaned = value.strip()
        return cleaned or None
    return None


def format_image_label(source: EvidenceSource) -> str:
    parts = [f'source_id={source.source_id}', f'role={source.role}']
    parts.append('FINAL_POST_RELEASE' if source.is_final else 'HISTORICAL_CONTEXT')
    if source.capture_stage:
        parts.append(f'capture_stage={source.capture_stage}')
    if source.frame_seq is not None:
        parts.append(f'frame_seq={source.frame_seq}')
    if source.turn_seq is not None:
        parts.append(f'turn_seq={source.turn_seq}')
    if source.session_ms is not None:
        parts.append(f'session_ms={source.session_ms}')
    if source.run_elapsed_ms is not None:
        parts.append(f'run_elapsed_ms={source.run_elapsed_ms}')
    if source.frame_age_ms is not None:
        parts.append(f'frame_age_ms={source.frame_age_ms}')
    if source.screenshot_id:
        parts.append(f'screenshot_id={source.screenshot_id}')
    return ', '.join(parts)


def _extract_final_observation(
    final_obs: Any,
) -> tuple[tuple[EvidenceSource, tuple[str, str, str], bytes] | None, str | None, str | None]:
    """Return (entry_or_none, evidence_error_or_none, missing_reason_or_none).

    Never guesses capture_stage or timebase from screenshot_id prefixes.
    Only an explicit capture_stage='post_release_refresh' with an explicit timebase
    ('run_elapsed_ms' or 'session_ms') is eligible as role='final_post_release', is_final=True.
    """
    if final_obs is None:
        return None, None, None
    if not isinstance(final_obs, dict):
        return None, f'final_observation must be a dict, got {type(final_obs).__name__}.', None
    if 'screenshots' not in final_obs or final_obs['screenshots'] is None:
        return None, None, None
    shots = final_obs['screenshots']
    if not isinstance(shots, list):
        return None, f'final_observation.screenshots must be a list, got {type(shots).__name__}.', None
    if not shots:
        return None, None, None
    shot = shots[0]
    if not isinstance(shot, dict):
        return None, f'final_observation.screenshots[0] must be a dict, got {type(shot).__name__}.', None

    mime = _clean_str(shot.get('mime_type')) or 'image/jpeg'
    try:
        decoded, cleaned_b64, size = decode_b64_image(shot.get('base64_image'), mime_type=mime, label='final_observation')
    except EvidenceValidationError as exc:
        return None, str(exc), None

    shot_id = _clean_str(shot.get('id'))
    raw_stage = _clean_str(shot.get('capture_stage'))
    stage: CaptureStage | None = raw_stage if raw_stage in _KNOWN_CAPTURE_STAGES else None
    raw_tb = _clean_str(shot.get('timebase'))
    seq = _nonneg_int(shot.get('seq'))
    at_ms = _nonneg_int(shot.get('at_ms'))

    frame_seq = turn_seq = session_ms = run_elapsed_ms = frame_age_ms = None
    timebase: Literal['session_ms', 'run_elapsed_ms', 'unknown'] = 'unknown'
    if raw_tb == 'session_ms':
        timebase = 'session_ms'
        frame_seq = seq
        session_ms = at_ms
        frame_age_ms = _nonneg_int(shot.get('frame_age_ms'))
    elif raw_tb == 'run_elapsed_ms':
        timebase = 'run_elapsed_ms'
        turn_seq = seq
        run_elapsed_ms = at_ms
    else:
        frame_seq = _nonneg_int(shot.get('frame_seq'))
        turn_seq = _nonneg_int(shot.get('turn_seq'))

    if raw_stage != 'post_release_refresh':
        if raw_stage == 'session_final_frame':
            missing_reason = (
                'Final observation came from capture_stage="session_final_frame" (captured during live '
                'control before release), not a post-release refresh; cannot confirm completion.'
            )
        elif stage is not None:
            missing_reason = (
                f'Final observation came from capture_stage={stage!r}, not "post_release_refresh"; '
                'cannot confirm post-release completion.'
            )
        elif raw_stage is not None:
            missing_reason = (
                'Final observation came from an unrecognized capture_stage, not "post_release_refresh"; '
                'cannot confirm post-release completion.'
            )
        else:
            missing_reason = (
                'Final observation lacks an explicit capture_stage="post_release_refresh" declaration; '
                'cannot confirm post-release completion.'
            )
        ctx_source = EvidenceSource(
            source_id='final_observation',
            kind='final_observation',
            role='historical_context',
            is_final=False,
            capture_stage=stage,
            frame_seq=frame_seq,
            turn_seq=turn_seq,
            session_ms=session_ms,
            run_elapsed_ms=run_elapsed_ms,
            frame_age_ms=frame_age_ms,
            timebase=timebase,
            screenshot_id=shot_id,
            observation_id=_clean_str(final_obs.get('observation_id')),
            image_size=size,
        )
        return (ctx_source, (format_image_label(ctx_source), mime, cleaned_b64), sha256(decoded).digest()), None, missing_reason

    if timebase == 'unknown':
        missing_reason = (
            'Final observation with capture_stage="post_release_refresh" lacks an explicit timebase '
            '("run_elapsed_ms" or "session_ms"); cannot confirm post-release terminal evidence.'
        )
        ctx_source = EvidenceSource(
            source_id='final_observation',
            kind='final_observation',
            role='historical_context',
            is_final=False,
            capture_stage='post_release_refresh',
            frame_seq=frame_seq,
            turn_seq=turn_seq,
            timebase='unknown',
            screenshot_id=shot_id,
            observation_id=_clean_str(final_obs.get('observation_id')),
            image_size=size,
        )
        return (ctx_source, (format_image_label(ctx_source), mime, cleaned_b64), sha256(decoded).digest()), None, missing_reason

    if timebase == 'run_elapsed_ms' and run_elapsed_ms is None:
        return None, 'post_release_refresh screenshot with timebase="run_elapsed_ms" requires non-negative integer at_ms.', None
    if timebase == 'session_ms' and session_ms is None:
        return None, 'post_release_refresh screenshot with timebase="session_ms" requires non-negative integer at_ms.', None

    source = EvidenceSource(
        source_id='final_observation',
        kind='final_observation',
        role='final_post_release',
        is_final=True,
        capture_stage='post_release_refresh',
        frame_seq=frame_seq,
        turn_seq=turn_seq,
        session_ms=session_ms,
        run_elapsed_ms=run_elapsed_ms,
        frame_age_ms=frame_age_ms,
        timebase=timebase,
        screenshot_id=shot_id,
        observation_id=_clean_str(final_obs.get('observation_id')),
        image_size=size,
    )
    return (source, (format_image_label(source), mime, cleaned_b64), sha256(decoded).digest()), None, None


def collect_goal_evidence(result: Any, episode: Any) -> GoalEvidenceBundle:
    """Extract the unique post-release final image plus up to 2 lazily decoded historical episode frames."""
    final_obs = getattr(result, 'final_observation', None)
    obs_entry, evidence_error, missing_reason = _extract_final_observation(final_obs)

    # Metadata-only pass over episode.frames: O(N) without decoding unused JPEGs.
    raw_frames = list(getattr(episode, 'frames', None) or ())
    context_warnings: list[str] = []
    meta_samples: list[tuple[int, int | None, bytes]] = []
    for sample in raw_frames:
        frame_seq = _nonneg_int(getattr(sample, 'frame', None))
        if frame_seq is None:
            context_warnings.append('Skipped episode sample with missing/invalid frame_seq.')
            continue
        raw_jpeg = getattr(sample, 'jpeg', None)
        if not isinstance(raw_jpeg, (bytes, bytearray)) or len(raw_jpeg) == 0:
            context_warnings.append(f'episode_frame:{frame_seq}: image bytes are empty or invalid.')
            continue
        meta_samples.append((frame_seq, _nonneg_int(getattr(sample, 'ms', None)), bytes(raw_jpeg)))

    if obs_entry is not None and obs_entry[0].is_final and meta_samples:
        final_src = obs_entry[0]
        last_frame, last_ms, _ = meta_samples[-1]
        if final_src.timebase == 'session_ms':
            if final_src.frame_seq is not None and final_src.frame_seq < last_frame:
                evidence_error = (
                    f'Stale final_observation: frame_seq={final_src.frame_seq} precedes '
                    f'latest episode frame_seq={last_frame}.'
                )
            elif final_src.session_ms is not None and last_ms is not None and final_src.session_ms < last_ms:
                evidence_error = (
                    f'Stale final_observation: session_ms={final_src.session_ms} precedes '
                    f'latest episode session_ms={last_ms}.'
                )

    entries: list[tuple[EvidenceSource, tuple[str, str, str], bytes]] = []
    seen_digests: set[bytes] = set()
    keep_obs_entry = obs_entry is not None and evidence_error is None
    if keep_obs_entry:
        seen_digests.add(obs_entry[2])

    # Select at most 2 context candidates before decoding any episode JPEG bytes.
    if meta_samples:
        last_frame, last_ms, _ = meta_samples[-1]
        selected: list[tuple[int, int | None, bytes]] = []
        if len(meta_samples) >= 2:
            earlier = meta_samples[:-1]
            if last_ms is not None:
                prev = min(earlier, key=lambda item: abs((item[1] or 0) - (last_ms - 1500)))
            else:
                prev = earlier[-1]
            if prev[0] != last_frame:
                selected.append(prev)
        selected.append(meta_samples[-1])

        for frame_seq, sample_ms, raw_bytes in selected:
            digest = sha256(raw_bytes).digest()
            if digest in seen_digests:
                continue
            try:
                decoded, size = decode_raster_bytes(raw_bytes, mime_type='image/jpeg', label=f'episode_frame:{frame_seq}')
            except EvidenceValidationError as exc:
                context_warnings.append(str(exc))
                continue
            seen_digests.add(digest)
            src = EvidenceSource(
                source_id=f'episode_frame:{frame_seq}',
                kind='episode_frame',
                role='historical_context',
                is_final=False,
                capture_stage='episode_sample',
                frame_seq=frame_seq,
                session_ms=sample_ms,
                timebase='session_ms',
                image_size=size,
            )
            b64 = base64.b64encode(decoded).decode('ascii')
            entries.append((src, (format_image_label(src), 'image/jpeg', b64), digest))

    if keep_obs_entry:
        entries.append(obs_entry)

    return GoalEvidenceBundle(
        sources=tuple(item[0] for item in entries),
        images=tuple(item[1] for item in entries),
        evidence_error=evidence_error,
        missing_reason=missing_reason if evidence_error is None else None,
        context_warnings=tuple(context_warnings),
    )
