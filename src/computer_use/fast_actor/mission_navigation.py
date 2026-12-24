"""Route conclusions carried between supervisor windows for a single tracked objective."""
from __future__ import annotations

import base64
from pathlib import Path
import re

from pydantic import Field

from ..realtime.policy import Contract


class Navigation(Contract):
    last_crossing: str = Field(max_length=220, description=(
        'Last verified change of place, with a from/to landmark or measured displacement. Empty if unknown.'))
    exhausted: list[str] = Field(description=(
        'Keep previously tested branches and concrete results, including returns, locked exits and '
        'uninformative map levels. Do not reject an exit on the basis of a camera turn or one collision.'))
    frontier: list[str] = Field(description=(
        'Remaining distinct, untested connections, each anchored to a known landmark. '
        'Remove a connection only after observing the outcome.'))
    test: str = Field(min_length=1, max_length=240, description=(
        'Current branch and its visible exit condition. Keep it until verified, refuted or superseded.'))


ROUTE_INSTRUCTIONS = (
    'Maintain navigation as a compact cumulative replacement for navigation_memory during traversal. '
    'Carry forward earlier evidence even when outside recent frames. Keep only relevant concise entries. '
    'Reset when the objective changes. Use null outside navigation. '
    'Prefer unfinished branches to a return through a known loop. A change of view is not travel. '
    'Do not spend another turn opening the same map without naming new information it can reveal. '
    'An unchanged region-level marker across verified movement cannot measure local progress. '
    'A historical objective image may show both the player and the tracked target on the SAME surface. '
    'When both are unambiguous, include their relative direction and source in the test. '
    'Compare successive tracked views only when their goal, scale, orientation and fixed landmarks agree. '
    'Record whether the marker closed on or diverged from the objective and the crossing between readings. '
    'Reconsider the route when losing ground, unless the detour tests a stated prerequisite. '
    'A locked route is a question about a prerequisite. Preserve the exact requirement and where it was '
    'seen, distinguish optional barriers from mandatory ones, and use read-only capability or inventory '
    'checks to distinguish missing, unequipped, and available options before repeating an interaction. '
    'Verify orientation and reachable exits with current local landmarks. Never transfer distances or '
    'headings across different surfaces or assume that an earlier player location is still current. '
    'If panels disagree, prefer a labeled local objective and test using a fresh same-surface displacement. '
    'Inspect the local connections, labels, elevation, reachable passages and visible interaction cues. '
    'When the plan remains sound, let the operator finish the current test. '
    'Assign one immediate action with a visible end condition. Avoid long speculative sequences. '
)


def archived_reference(report_path: Path, report) -> bytes | None:
    """Only a locally generated record key can identify a sibling objective image."""
    key = re.fullmatch(r'(\d+)-([a-f0-9]{32})', report_path.stem)
    if not key or int(key[1]) != report.time_ns:
        raise ValueError('Unexpected mission report key')
    folder = report_path.parent/key[2]/'objectives'
    matches = list(folder.glob(f'{report.time_ns}-{report.brief.objective.frame}-*.jpg'))
    if len(matches) > 1:
        raise ValueError('Ambiguous archived objective')
    if matches:
        return matches[0].read_bytes()
    # Earlier replays retained the text reading only.
    if report.phase == 'observe':
        raise FileNotFoundError(f'Missing objective reference for {report.time_ns}')
    return None


class ObjectiveHistory:
    """Keep two different views from the same uninterrupted tracked step."""

    def __init__(self):
        self.current = None
        self.latest = None
        self.previous = None

    def same_step(self, reading):
        return self.current is not None and (reading.title, reading.step) == (self.current.title, self.current.step)

    def restore(self, path, report):
        reading = report.brief.objective
        if self.current is None:
            self.current = reading
            self.latest = archived_reference(path, report)
        elif not self.same_step(reading):
            return True
        elif self.latest:
            older = archived_reference(path, report)
            if older and older != self.latest:
                self.previous = older
        return self.previous is not None or self.latest is None

    def record(self, reading, jpeg):
        if not self.same_step(reading):
            self.previous = None
        elif jpeg != self.latest:
            self.previous = self.latest
        self.current, self.latest = reading, jpeg

    def prepend(self, images, selected):
        for label, reference in [('latest', self.latest), ('earlier', self.previous)]:
            if reference and all(jpeg != reference for _, _, jpeg in selected):
                images.insert(0, (f'Historical tracked objective ({label}). Not current. Do not cite or act on it.',
                                  'image/jpeg', base64.b64encode(reference).decode('ascii')))


def save_objective(folder, report, selected):
    n = report.brief.objective.frame
    _, ms, jpeg = next(sample for sample in selected if sample[0] == n)
    path = folder/'objectives'/f'{report.time_ns}-{n}-{ms}.jpg'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(jpeg)
    return jpeg


def prior_navigation(history):
    for report in reversed(history):
        if report.brief.navigation:
            return report.brief.navigation.model_dump()
        if report.brief.objective:
            break
    return None
