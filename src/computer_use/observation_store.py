"""Observation credentials, ownership, invalidation and post-input refresh receipts."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import asdict

from src.runtime_cancellation import CancellationRequested
from .contracts import ComputerUseError
from .observations import collect_observations, observation_options

MAX_RETAINED_BYTES = 48 * 1024**2


class ObservationStore:
    """Access only under the owning ComputerUseService desktop lease."""

    def __init__(self, backend, shared, clock, ttl, capacity):
        self.backend = backend
        self.shared = shared
        self.clock = clock
        self.ttl = ttl
        self.capacity = capacity
        self.generation = 0
        self.entries = OrderedDict()

    def refresh(
        self,
        owner,
        target,
        refresh_window,
        method,
        options,
        cancel,
        pointer_feedback=None,
        pre_thumbnail=None,
        previous_transient_ids=(),
        extra_receipt=None,
    ):
        receipt = {
            'input_window': target,
            'input_source': 'agent',
            'action': method,
            'input_dispatched': True,
            'result_verified': False,
            'previous_observation_consumed': True,
        }
        if extra_receipt:
            receipt.update(extra_receipt)
        if pointer_feedback is not None:
            receipt['dispatched_pointer_points'] = [asdict(point) for point in pointer_feedback.points]
        try:
            window = self.backend.resolve(refresh_window)
            state = self.observe(
                owner, window, options, cancel, pointer_feedback,
                pre_thumbnail=pre_thumbnail,
                previous_transient_ids=previous_transient_ids,
                allow_empty=True,
            )
        except CancellationRequested:
            raise
        except Exception as exc:
            return {
                **receipt,
                'status': 'error',
                'phase': 'post_action_observation',
                'error': f'{type(exc).__name__}: {exc}',
                'observation_available': False,
                'next': 'Input was already sent. Do not repeat it blindly. Reacquire the remaining window and observe to determine the outcome.',
            }
        for shot in state.get('screenshots', []):
            if 'controls' in receipt and shot['window']['id'] == target['id']:
                shot['controls'] = receipt['controls']
        return {**state, **receipt, 'observation_available': True}

    def observe(
        self,
        owner,
        window,
        args,
        cancel,
        pointer_feedback=None,
        *,
        pre_thumbnail=None,
        previous_transient_ids=(),
        allow_empty: bool = False,
    ):
        for token, item in list(self.entries.items()):
            if item.owner == owner:
                del self.entries[token]
        options = observation_options(args, allow_empty=allow_empty)
        result, observations = collect_observations(
            self.backend, owner, window, options, cancel,
            clock=self.clock,
            generation=self._generation(),
            ttl=self.ttl,
            pointer_feedback=pointer_feedback,
            pre_thumbnail=pre_thumbnail,
            previous_transient_ids=previous_transient_ids,
        )
        now = self.clock()
        for token, item in list(self.entries.items()):
            if item.owner == owner or now - item.created > self.ttl:
                del self.entries[token]
        self.entries.update(observations)
        while len(self.entries) > self.capacity:
            self.entries.popitem(last=False)
        retained = 0
        for item in reversed(self.entries.values()):
            if item.reference_image:
                retained += len(item.reference_image)
                if retained > MAX_RETAINED_BYTES:
                    item.reference_image = None
                    item.reference_error = 'Reference image evicted. Observe the window again.'
        return result

    def _lookup(self, owner, args):
        token = args.get('observation_id') or args.get('screenshotId')
        observation = self.entries.get(token)
        if (observation is None or observation.owner != owner or
                observation.generation != self._generation() or self.clock() - observation.created > self.ttl):
            raise ComputerUseError('Observation is missing, expired, or already consumed; call get_window_state.')
        if args.get('screenshotId') and args['screenshotId'] != token:
            raise ComputerUseError('screenshotId must match observation_id.')
        return observation

    def bound_window(self, owner, args):
        return dict(self._lookup(owner, args).window)

    def require(self, owner, window, args):
        observation = self._lookup(owner, args)
        for field in ('id', 'app', 'pid', 'process_started'):
            if observation.window[field] != window[field]:
                raise ComputerUseError('Observation belongs to another window or process.')
        if args.get('element_index') is None and any(args.get(k) is not None for k in ('x', 'y', 'from_x', 'to_x')):
            if not observation.has_image:
                raise ComputerUseError('Coordinate input requires a screenshot observation.')
        return observation

    def invalidate(self):
        self.generation += 1
        if self.shared:
            self.shared.bump()
        self.entries.clear()

    def _generation(self):
        return self.shared.epoch() if self.shared else self.generation
