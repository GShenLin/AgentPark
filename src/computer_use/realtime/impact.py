"""Immutable timing evidence. A meter observation is never a defense or an input command."""
from __future__ import annotations

from typing import Literal

from pydantic import Field, model_validator

from .action_space import LiveDispatchControl
from .guard_timing import compatible_hold
from .policy import Contract

# Forecast-to-contact alignment tolerance (ms) shared by evidence consumers and capture.
MAX_PREDICTION_ERROR_MS = 240


class ResponseWindow(Contract):
    control: LiveDispatchControl
    companion: LiveDispatchControl | None
    hold_ms: int = Field(gt=0)
    earliest_ms: int = Field(ge=0)
    latest_ms: int = Field(ge=0)

    @model_validator(mode='after')
    def valid(self):
        if self.latest_ms > self.earliest_ms or self.control == self.companion:
            raise ValueError('Invalid observed response interval.')
        return self


class ImpactEvidence(Contract):
    key: str = Field(pattern='^[0-9a-f]{32}$')
    response: ResponseWindow | None
    before: float
    after: float
    reaction_ms: int = Field(ge=0)
    gap_ms: int | None = Field(default=None, gt=0)
    # All times use the first measured drop, not the later confirmation.
    press_lead_ms: int | None = None
    release_lead_ms: int | None = None
    overlap: bool = False
    missing_companion: bool = False
    predicted_move: int | None = None
    predicted_frame: int | None = None
    parent_key: str | None = Field(default=None, pattern='^[0-9a-f]{32}$')
    predicted_error_ms: int | None = None
    previous_request_ms: int | None = None

    @model_validator(mode='after')
    def valid(self):
        if self.after >= self.before:
            raise ValueError('An impact observation requires a discrete drop.')
        if self.response is None and self.press_lead_ms is not None:
            raise ValueError('Cannot attribute an edge without an observed control.')
        return self


class TimingProposal(Contract):
    evidence: ImpactEvidence
    finding: Literal['no_response_plan', 'shared_or_confounded', 'incomplete_chord', 'no_press',
                     'late', 'released_early', 'overlap_with_drop']
    anchor_frame: int | None
    observed_horizon_ms: int | None
    target_lead_ms: int | None
    after_anchor_ms: int | None
    next_test: Literal['identify_response', 'require_earlier_cue', 'isolate_control',
                       'complete_chord', 'advance', 'delay', 'vary_lead', 'first_trial',
                       'change_response', 'require_visual_cue']

    @model_validator(mode='after')
    def within_actor_interval(self):
        lead, plan = self.target_lead_ms, self.evidence.response
        if lead is not None and (not plan or not plan.latest_ms <= lead <= plan.earliest_ms):
            raise ValueError('Proposed timing outside observed Actor interval.')
        if (self.anchor_frame is None) != (self.observed_horizon_ms is None):
            raise ValueError('Incomplete approach evidence.')
        if self.after_anchor_ms is not None:
            if (lead is None or self.observed_horizon_ms is None or self.after_anchor_ms < 0
                    or lead+self.after_anchor_ms != self.observed_horizon_ms):
                raise ValueError('Inconsistent intervention time.')
        return self

    def experiment(self, plan, *, available_ms, pending):
        """Adapt the proposal to the current Actor's interval without restoring any prior controls."""
        low, high = plan.latest_ms, min(plan.earliest_ms, available_ms)
        observed = self.evidence.response
        compatible = bool(
            observed and (observed.control, observed.companion) == (plan.control, plan.companion)
            and compatible_hold(observed.hold_ms, plan.hold_ms)
        )
        requested = self.target_lead_ms if compatible else None
        if requested is not None and low <= requested <= high and requested not in pending:
            return requested
        if not pending:
            return round((low+high)/2)
        # Explore the largest unsampled interval if that timing was already tested.
        sampled = sorted({low, high, *(v for v in pending if low <= v <= high)})
        if len(sampled) == 1:
            return low
        left, right = max(zip(sampled, sampled[1:]), key=lambda p: p[1]-p[0])
        return round((left+right)/2)

    def describe(self):
        return self.model_dump(exclude_none=True, exclude={'evidence': {'key'}})


class TimingExperiment(Contract):
    """A reviewed move's proposed experiment. Count results only from actual isolated actions."""
    key: str
    response: ResponseWindow
    lead_ms: int = Field(ge=0)
    finding: str
    next_test: str
