"""Short-lived visual junctions. Only current-frame exits can become targets."""
from __future__ import annotations

from dataclasses import dataclass, field
import base64

import cv2
import numpy as np

from ..contracts import ComputerUseError
from ..realtime.combat_observation import explicit_combat_intent
from ..realtime.policy import Box
from .live import LiveDecisionError
from .passage_sequence import PassageSequence
from .progress import Image
from .route_memory import ViewGeometry
from .visual_alignment import alignments


def geometry(image: Image) -> ViewGeometry | None:
    pixels = cv2.imdecode(np.frombuffer(base64.b64decode(image[2], validate=True), np.uint8),
                          cv2.IMREAD_GRAYSCALE)
    if pixels is None:
        raise ComputerUseError('Unreadable junction observation.')
    return ViewGeometry.extract(pixels)


@dataclass(eq=False)
class Exit:
    box: Box
    stops: int = 0
    returns: int = 0

    @property
    def cost(self):
        return self.stops + self.returns


@dataclass(eq=False)
class Junction:
    frame: int
    image: Image
    features: ViewGeometry
    size: tuple[int, int]
    exits: list[Exit]
    departure: Exit | None = None
    policy: int | None = None
    key: str | None = None
    away: bool = False

    def project(self, features: ViewGeometry):
        if features.area != self.features.area:
            return None
        layer = next(alignments(self.features, features), None)
        if layer is None or layer.inliers * 2 <= layer.candidates:
            return None
        # Only compare similar viewpoints. Reject zooms, tilted overlays and
        # small feature islands, even when some descriptors match very well.
        a, b = layer.matrix[0, :2]
        if not .8 <= a <= 1.2 or abs(b) > .15:
            return None
        size = np.array(self.size)
        scale = np.array([features.area.width, features.area.height]) / size
        points = []
        for exit in self.exits:
            box = exit.box
            center = np.array([box.x + box.width/2, box.y + box.height/2])
            points.append((layer.matrix @ np.append(center*scale, 1.)) / scale)
        return points


@dataclass(frozen=True)
class Choice:
    junction: Junction
    index: int
    selected: Exit
    key: str
    replaces: Junction | None = None


@dataclass
class Exploration:
    # This stack contains only decision points. It stores neither input scripts
    # nor a claim that a view identifies an absolute world position.
    stack: list[Junction] = field(default_factory=list)
    pending: tuple[int, Choice] | None = None
    current: Junction | None = None
    projected: list = field(default_factory=list)
    hint: str = ''
    reference: Image | None = None
    suspended: bool = False
    sequence: PassageSequence = field(default_factory=PassageSequence)

    def reset(self):
        self.stack.clear()
        self.sequence.samples.clear()
        self.pending = self.current = self.reference = None
        self.projected = []
        self.hint = ''

    def observe_passage(self, frame, gray):
        if self.suspended:
            return
        match = self.sequence.observe(frame, gray)
        if match:
            self.hint += (f' Possible repeated passage resembling frames {match[0]} to {match[1]} '
                          'in the same order. Verify landmarks and goal progress. If looping, look '
                          'for a missed branch. This does not locate an exit or prove a blockage.')

    def plan(self, decision, drive, frame, image, detector, forward):
        """Single approaches teach the next review. Only explicit alternatives permit a redirect."""
        if decision.alternate_exits and drive.keys != [forward]:
            raise LiveDecisionError('alternate_exits requires the current forward binding.')
        if (self.suspended or decision.kind != 'drive' or not drive or not drive.travel
                or drive.view != 'track' or drive.keys != [forward] or decision.map_view
                or drive.chunk or drive.watch or drive.icon_watch or drive.on_stillness
                or decision.take_over or decision.if_obstructed or explicit_combat_intent(drive, decision=decision)):
            return drive, None
        size = detector.area.width, detector.area.height
        boxes = [drive.target, *decision.alternate_exits]
        if any(b.x + b.width > size[0] or b.y + b.height > size[1] for b in boxes):
            raise LiveDecisionError('All exits must be inside the current viewport.')
        choice = self.choose(image, frame.seq, boxes, size, forward, detector.viewport(frame.pixels))
        if choice and choice.index:
            drive = drive.model_copy(update={'target': boxes[choice.index]})
        return drive, choice

    def choose(self, image: Image, frame: int, boxes: list[Box], size, key: str,
               viewport=None) -> Choice | None:
        """Prepare without mutation. Validation, tracking and publication can still fail."""
        if self.suspended:
            return None
        if self.current is None:
            features = geometry(image) if viewport is None else ViewGeometry.extract(viewport)
            if features is None:
                return None
            junction = Junction(frame, image, features, size, [Exit(b) for b in boxes])
            return Choice(junction, 0, junction.exits[0], key)

        node = self.current
        if size != node.size:
            return None
        # No nearest-neighbour guess: the reprojected landmark must still
        # be inside exactly one of the actor's disjoint current boxes.
        mapped = [[e for e, p in zip(node.exits, self.projected) if box.contains(*p)]
                  for box in boxes]
        if any(len(items) > 1 for items in mapped):
            return None
        if len(boxes) > len(node.exits) and sum(map(len, mapped)) == len(node.exits):
            # Accept newly visible passages only when we can account for every old one.
            features = geometry(image) if viewport is None else ViewGeometry.extract(viewport)
            if features is None:
                return None
            exits = [Exit(box, old[0].stops, old[0].returns) if old else Exit(box)
                     for box, old in zip(boxes, mapped)]
            updated = Junction(frame, image, features, size, exits)
            index = min(range(len(exits)), key=lambda i: exits[i].cost)
            return Choice(updated, index, exits[index], key, replaces=node)
        if not all(mapped):
            return None
        exits = [items[0] for items in mapped]
        index = min(range(len(exits)), key=lambda i: exits[i].cost)
        return Choice(node, index, exits[index], key)

    def publish(self, policy: int, choice: Choice):
        self.pending = policy, choice

    def observed_policy(self, writer, captured: float) -> int | None:
        """A hold from before policy activation can also appear in the interval totals."""
        if self.pending:
            expected, choice = self.pending
            travel = writer.travel
            if travel.policy == expected:
                active = (choice.key in travel.held_keys and travel.held_since is not None
                          and travel.held_since < captured)
                released = (travel.last_end is not None and writer.policy_started_at < travel.last_end <= captured)
                if not (active or released or travel.stopped):
                    return None
        return writer.generation

    def _confirm(self, policy, row):
        if not self.pending or policy is None:
            return
        expected, choice = self.pending
        if policy != expected:
            self.pending = None
            return
        moves = row['move_ms'] or {}
        if not moves.get(choice.key):
            return
        self.pending = None
        node = choice.junction
        if choice.replaces in self.stack:
            self.stack[self.stack.index(choice.replaces):] = [node]
        elif node in self.stack:
            del self.stack[self.stack.index(node)+1:]
        else:
            self.stack.append(node)
            if len(self.stack) > 16:
                # Prefer to keep forks across a long corridor of single landmarks.
                old = next((j for j in self.stack[:-1] if len(j.exits) == 1), self.stack[0])
                self.stack.remove(old)
        node.departure = choice.selected
        node.policy = policy
        node.key = choice.key
        node.away = False

    def observe(self, policy, row, image: Image, *, combat, state):
        self.current = self.reference = None
        self.projected = []
        self.hint = ''
        self.suspended = bool(combat or state.get('gauge_triggered') or state.get('active_reaction')
                              or state.get('watch_triggered') or row['interrupted'] or row['withheld']
                              or row['player_assisted'] or row['stillness_reflex']
                              or row['active_stillness_reflex'] or any(e.get('yielded') for e in row['stillness']))
        if self.suspended:
            self.reset()
            return
        if not self.stack and not self.pending:
            return
        self._confirm(policy, row)
        if not self.stack:
            return
        features = geometry(image)
        if features is None:
            return
        matches = [(j, p) for j in self.stack if (p := j.project(features)) is not None]
        if len(matches) > 1:
            self.suspended = True
            self.hint = 'Ambiguous junction match. Inspect the surroundings before choosing a branch.'
            return
        if matches:
            self.current, self.projected = matches[0]
        # A camera scan, blank frame, or a submitted but never executed
        # command cannot create a return. Never call a return a blocked exit.
        moved = bool(row['move_ms'] and not row['same_background'] and not row['dx'] and not row['dy'])
        for node in self.stack:
            if not node.departure:
                continue
            if node is not self.current:
                if moved:
                    node.away = True
            elif node.away and moved:
                node.departure.returns += 1
                node.departure = None
                node.away = False

        stops = [e for e in row['stillness'] if e['state'] == 'stopped' and e['policy'] == policy
                 and not e.get('no_reported_actor_input') and not e.get('stillness_yaw')]
        if self.current:
            node = self.current
            if node.departure and node.policy == policy and any(node.key in e['keys'] for e in stops):
                node.departure.stops += 1
                node.departure = None
            seen = [(round(x), round(y), e.stops, e.returns)
                    for e, (x, y) in zip(node.exits, self.projected)
                    if 0 <= x < node.size[0] and 0 <= y < node.size[1]]
            self.hint = (f'Possible route revisit from frame {node.frame}. Projected exits '
                         f'[x,y,stops,returns]: {seen}. Check current ground. Prefer untried branches '
                         'if still appropriate. A return does not prove an obstruction.')
            if len(node.exits) == 1 and node.exits[0].cost:
                self.hint += ' Inspect side passages and offer any new safe alternatives.'
            if not all(e.cost for e in node.exits):
                return
        elif not stops:
            return
        for node in reversed(self.stack):
            if node is self.current or not any(e.cost == 0 and e is not node.departure for e in node.exits):
                continue
            self.hint += (f' If at a dead end, retrace to the earlier fork at frame {node.frame} '
                          'with unexplored exits. Locate it visually. Never reuse old screen coordinates.')
            self.reference = (f'Previous fork frame {node.frame} (historical, not a current target)',
                              *node.image[1:])
            break
