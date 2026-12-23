"""Bounded, thread-safe lifecycle journal for scheduled guard appointments and trials."""
from __future__ import annotations

from collections import Counter, deque
from collections.abc import Callable
from threading import Lock

from .horizon_contracts import (
    CANCEL_REASONS,
    Appointment,
    appointment_ref,
    copy_journal_entry,
    trial_primary_pressed,
)
from .move_clock import Forecast, GuardPlan
from .move_playbook import MoveCounter
from .opportunity_journal import OpportunityTimeline, materialize_opportunities

MAX_RECENT_JOURNAL = 128
MAX_RETAINED_RETIREMENTS = 512
MAX_ACTIVE_APPOINTMENTS = 64
MAX_LIVE_DISPATCHED = 64


class GuardJournal:
    """Retain guard opportunities, bounded retirement receipts, and dispatched trials."""

    def __init__(self):
        self._lock = Lock()
        self.recent = deque(maxlen=MAX_RECENT_JOURNAL)
        self.opportunities = deque()
        self.trials = deque()
        self.retirements: deque[dict] = deque(maxlen=MAX_RETAINED_RETIREMENTS)
        self.recent_retirements: deque[dict] = deque(maxlen=MAX_RECENT_JOURNAL)
        self._next_id = 0
        self._active: dict[int, dict] = {}
        self._live_dispatched: deque[tuple[dict, dict]] = deque(maxlen=MAX_LIVE_DISPATCHED)
        self._clock_ms: Callable[[], int] | None = None
        self._trial_journal = None
        self._timeline = OpportunityTimeline()
        self._pending_offer: tuple[int, dict] | None = None
        self._last_dispatch_ms: int | None = None

    def bind_evidence(self, *, clock_ms: Callable[[], int], trial_journal=None) -> None:
        """Attach scheduler session clock and TrialEventJournal so bounded clips share one timeline."""
        with self._lock:
            self._clock_ms = clock_ms
            if trial_journal is not None:
                self._trial_journal = trial_journal

    @property
    def has_trial_journal(self) -> bool:
        return self._trial_journal is not None

    def trials_at(self, last_frame: int, *, through_ms: int, first_frame: int = 0) -> tuple[dict, ...]:
        journal = self._trial_journal
        if journal is None:
            return ()
        return journal.at(last_frame, through_ms=through_ms, first_frame=first_frame)

    def latest_response_frame(self, last_frame: int, *, through_ms: int,
                              after_frame: int, reasons: frozenset[str]) -> int | None:
        journal = self._trial_journal
        if journal is None:
            return None
        return journal.latest_response_frame(
            last_frame, through_ms=through_ms, after_frame=after_frame, reasons=reasons,
        )

    def clear_dispatch_ms(self) -> None:
        with self._lock:
            self._last_dispatch_ms = None

    def take_dispatch_ms(self) -> int | None:
        with self._lock:
            ms = self._last_dispatch_ms
            self._last_dispatch_ms = None
            return ms

    def _current_ms_locked(self, at_ms: int | None = None) -> int | None:
        if at_ms is not None:
            return at_ms
        return self._clock_ms() if self._clock_ms is not None else None

    def _flush_pending_offer_locked(self) -> None:
        if self._pending_offer is None:
            return
        pending_ms, entry = self._pending_offer
        self._pending_offer = None
        self._timeline.record_locked(pending_ms, entry)

    def _commit_entries_locked(self, entries: tuple[dict, ...], *, at_ms: int | None = None) -> int | None:
        ms = self._current_ms_locked(at_ms)
        if ms is not None:
            for entry in entries:
                self._timeline.record_locked(ms, entry)
        return ms

    def offer(self, entry: dict) -> None:
        with self._lock:
            self._flush_pending_offer_locked()
            self.recent.append(entry)
            self.opportunities.append(entry)
            ms = self._current_ms_locked()
            if ms is not None:
                self._pending_offer = (ms, entry)

    def _matches_active_locked(self, item: Appointment) -> dict | None:
        if item.appointment_id is None:
            return None
        entry = self._active.get(item.appointment_id)
        if entry is None:
            return None
        if entry.get('policy') != item.generation or entry.get('frame') != item.forecast.frame:
            return None
        if entry.get('lifecycle') != 'scheduled':
            return None
        return entry

    def schedule(self, entry: dict, forecast: Forecast, *, generation: int, epoch, due: float, end: float,
                 lead: int, plan: GuardPlan | MoveCounter, per_move: bool,
                 previous: Appointment | None = None) -> Appointment:
        with self._lock:
            if self._pending_offer is not None and self._pending_offer[1] is entry:
                self._pending_offer = None
            else:
                self._flush_pending_offer_locked()
            self._next_id += 1
            appt_id = self._next_id
            due_ms = forecast.contact_ms - lead
            item = Appointment(
                forecast, generation, epoch, due, end, lead,
                plan=plan, per_move=per_move, appointment_id=appt_id, due_ms=due_ms,
                actor_frame=entry.get('actor_frame'),
            )
            entry.update(status='scheduled', lead_ms=lead, appointment_id=appt_id,
                         due_ms=due_ms, lifecycle='scheduled')
            self._active[appt_id] = entry
            while len(self._active) > MAX_ACTIVE_APPOINTMENTS:
                self._active.pop(next(iter(self._active)))
            changed: list[dict] = []
            if previous is not None:
                prev_entry = self._active.get(previous.appointment_id) if previous.appointment_id is not None else None
                reason = 'replaced_earlier_due' if previous.epoch is epoch else 'replaced_epoch_changed'
                replaced_by = appointment_ref(item)
                if self._retire_locked(previous, lifecycle='replaced', reason=reason,
                                       replaced_by=replaced_by) is not None:
                    entry['replaces'] = appointment_ref(previous)
                    if prev_entry is not None:
                        changed.append(prev_entry)
            changed.append(entry)
            self._commit_entries_locked(tuple(changed))
            return item

    def cancel(self, item: Appointment | None, reason: str, *, policy: int | None = None,
               frame: int | None = None, captured_ms: int | None = None,
               next_guard_control: str | None = None, include_next_guard: bool = False,
               control: str | None = None, measuring: bool | None = None) -> dict | None:
        if item is None:
            return None
        if reason not in CANCEL_REASONS:
            raise ValueError(f'Unknown appointment cancel reason: {reason}')
        context = {
            k: v for k, v in (
                ('policy', policy), ('frame', frame), ('captured_ms', captured_ms),
                ('control', control), ('measuring', measuring),
            ) if v is not None
        }
        if include_next_guard:
            context['next_guard_control'] = next_guard_control
        with self._lock:
            self._flush_pending_offer_locked()
            target_entry = self._active.get(item.appointment_id) if item.appointment_id is not None else None
            receipt = self._retire_locked(item, lifecycle='cancelled', reason=reason, cancelled_by=context or None)
            if receipt is not None and target_entry is not None:
                self._commit_entries_locked((target_entry,))
            return receipt

    def _retire_locked(self, item: Appointment, *, lifecycle: str, reason: str,
                       replaced_by: dict | None = None, cancelled_by: dict | None = None) -> dict | None:
        f = item.forecast
        if item.appointment_id is not None:
            entry = self._matches_active_locked(item)
            if entry is None:
                return None
            self._active.pop(item.appointment_id)
            entry['lifecycle'] = lifecycle
            entry['cancel_reason'] = reason
            if replaced_by is not None:
                entry['replaced_by'] = replaced_by
            if cancelled_by is not None:
                entry['cancelled_by'] = cancelled_by
        receipt: dict = dict(
            appointment_id=item.appointment_id, frame=f.frame, policy=item.generation, move=f.move,
            control=item.plan.control if item.plan is not None else None, lead_ms=item.lead,
            contact_ms=f.contact_ms,
            due_ms=item.due_ms if item.due_ms is not None else f.contact_ms - item.lead,
            per_move=bool(item.per_move), lifecycle=lifecycle, cancel_reason=reason,
        )
        if f.impact_key is not None:
            receipt['impact_key'] = f.impact_key
        if replaced_by is not None:
            receipt['replaced_by'] = replaced_by
        if cancelled_by is not None:
            receipt['cancelled_by'] = cancelled_by
        self.retirements.append(receipt)
        self.recent_retirements.append(receipt)
        return copy_journal_entry(receipt)

    def _apply_trial_state_locked(self, entry: dict, event: dict, *, track_if_active: bool) -> tuple[bool, bool]:
        if entry.get('lifecycle') in ('replaced', 'cancelled'):
            return False, False
        if (entry.get('appointment_id') != event.get('appointment_id')
                or entry.get('policy') != event.get('policy')
                or entry.get('frame') != event.get('frame')):
            return False, False
        state = event.get('state')
        pressed = trial_primary_pressed(event)
        if pressed:
            lifecycle = 'executed'
        elif state == 'active':
            lifecycle = 'dispatched'
        elif state in ('stale', 'late', 'learned_unavailable', 'busy'):
            lifecycle = 'dispatch_rejected'
        else:
            lifecycle = 'dispatched_unpressed'
        changed = (
            entry.get('trial_state') != state
            or entry.get('pressed') != pressed
            or entry.get('lifecycle') != lifecycle
        )
        entry['trial_state'] = state
        entry['pressed'] = pressed
        entry['lifecycle'] = lifecycle
        still_active = state == 'active'
        if still_active and track_if_active:
            self._live_dispatched.append((entry, event))
        return still_active, changed

    def _sync_dispatched_locked(self, *, at_ms: int | None = None) -> None:
        self._flush_pending_offer_locked()
        if not self._live_dispatched:
            return
        remaining: deque[tuple[dict, dict]] = deque(maxlen=MAX_LIVE_DISPATCHED)
        changed_entries: list[dict] = []
        for entry, event in self._live_dispatched:
            still_active, changed = self._apply_trial_state_locked(entry, event, track_if_active=False)
            if changed:
                changed_entries.append(entry)
            if still_active:
                remaining.append((entry, event))
        self._live_dispatched = remaining
        if changed_entries:
            self._commit_entries_locked(tuple(changed_entries), at_ms=at_ms)

    def record_dispatch(self, item: Appointment, event: dict) -> bool:
        with self._lock:
            self._flush_pending_offer_locked()
            if item.appointment_id is None:
                self.trials.append(event)
                self._last_dispatch_ms = self._current_ms_locked()
                return True
            entry = self._matches_active_locked(item)
            if entry is None:
                return False
            if event.get('policy') != item.generation or event.get('frame') != item.forecast.frame:
                return False
            self._active.pop(item.appointment_id)
            event['appointment_id'] = item.appointment_id
            self.trials.append(event)
            self._apply_trial_state_locked(entry, event, track_if_active=True)
            self._last_dispatch_ms = self._commit_entries_locked((entry,))
            return True

    def sync_dispatched(self, *, at_ms: int | None = None) -> None:
        with self._lock:
            self._sync_dispatched_locked(at_ms=at_ms)

    def trim(self, first_frame: int) -> None:
        with self._lock:
            if self._pending_offer is not None and self._pending_offer[1]['frame'] < first_frame:
                self._pending_offer = None
            else:
                self._flush_pending_offer_locked()
            for events in (self.opportunities, self.trials, self.retirements):
                while events and events[0]['frame'] < first_frame:
                    events.popleft()
            self._timeline.trim_locked(first_frame)
            trial_journal = self._trial_journal
        if trial_journal is not None:
            trial_journal.trim(first_frame)

    def snapshot(self, history, first_frame: int, last_frame: int) -> tuple[dict, ...]:
        with self._lock:
            self._sync_dispatched_locked()
            trials = tuple(self.trials)
        recent = tuple(history)
        known = {id(t) for t in recent}
        older = (t for t in trials if id(t) not in known)
        return tuple(copy_journal_entry(t) for t in (*older, *recent)
                     if first_frame <= t['frame'] <= last_frame)

    def retirement_snapshot(self, first_frame: int | None = None, last_frame: int | None = None) -> tuple[dict, ...]:
        with self._lock:
            items = tuple(self.retirements)
        return tuple(
            copy_journal_entry(r) for r in items
            if (first_frame is None or r['frame'] >= first_frame)
            and (last_frame is None or r['frame'] <= last_frame)
        )

    def opportunity_snapshot(self, first_frame: int | None = None, last_frame: int | None = None) -> tuple[dict, ...]:
        with self._lock:
            self._sync_dispatched_locked()
            items = tuple(self.opportunities)
        return tuple(
            copy_journal_entry(o) for o in items
            if (first_frame is None or o['frame'] >= first_frame)
            and (last_frame is None or o['frame'] <= last_frame)
        )

    def opportunity_snapshot_at(self, first_frame: int | None = None, last_frame: int | None = None, *,
                                through_ms: int) -> tuple[dict, ...]:
        """Return isolated opportunity snapshots as of <= through_ms (or live snapshot when no clock is bound)."""
        with self._lock:
            if self._clock_ms is None:
                self._sync_dispatched_locked()
                items = tuple(self.opportunities)
                matched = [
                    o for o in items
                    if (first_frame is None or o['frame'] >= first_frame)
                    and (last_frame is None or o['frame'] <= last_frame)
                ]
            else:
                self._sync_dispatched_locked()
                matched = self._timeline.select_locked(first_frame, last_frame, through_ms=through_ms)
        return materialize_opportunities(matched)

    def recent_opportunities_snapshot(self) -> list[dict]:
        """Return synchronized deep-copied recent guard opportunities (bounded maxlen=128)."""
        with self._lock:
            self._sync_dispatched_locked()
            items = tuple(self.recent)
        return [copy_journal_entry(o) for o in items]

    def recent_trials_snapshot(self, history) -> list[dict]:
        """Return synchronized deep-copied recent trial history (bounded maxlen=64)."""
        with self._lock:
            self._sync_dispatched_locked()
            items = tuple(history)
        return [copy_journal_entry(t) for t in items]

    def lifecycle_summary(self, first_frame: int | None = None, last_frame: int | None = None) -> dict:
        offers = self.opportunity_snapshot(first_frame, last_frame)
        scheduled = [o for o in offers if o.get('status') == 'scheduled']
        return {
            'offered': len(offers),
            'scheduled': len(scheduled),
            'pressed': sum(bool(o.get('pressed')) for o in scheduled),
            'lifecycles': dict(Counter(o.get('lifecycle', 'scheduled') for o in scheduled)),
            'cancel_reasons': dict(Counter(o['cancel_reason'] for o in scheduled if o.get('cancel_reason'))),
            'trial_states': dict(Counter(o['trial_state'] for o in scheduled if o.get('trial_state'))),
        }


__all__ = [
    'GuardJournal',
    'MAX_ACTIVE_APPOINTMENTS',
    'MAX_LIVE_DISPATCHED',
    'MAX_RECENT_JOURNAL',
    'MAX_RETAINED_RETIREMENTS',
]
