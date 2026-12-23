"""Regression tests for delayed-review attribution and progress boundaries in ProgressLedger.context()."""
from __future__ import annotations

import json
from threading import Event

from src.computer_use.fast_actor.advisory import ParallelAdvisor
from src.computer_use.fast_actor.progress import EffectReview, ProgressLedger


def _review(effect: str, *, milestone: str = '', place: str | None = None,
            goal_progress: str | None = None, affected_subject: str | None = None) -> EffectReview:
    if goal_progress is None:
        goal_progress = 'advances_goal' if milestone else ('unclear' if effect == 'uncertain' else 'neutral')
    if affected_subject is None:
        affected_subject = ('route_or_stage' if effect == 'crossed'
                            else 'goal_target' if effect in ('verified_action', 'objective_changed')
                            else 'unclear' if effect == 'uncertain' else 'unrelated_or_view')
    return EffectReview(
        place=place or ('lower' if effect == 'unchanged' else 'edge'),
        revisit=None,
        effect=effect,
        goal_progress=goal_progress,
        affected_subject=affected_subject,
        limitation='',
        evidence='marker changed' if milestone else 'no crossing',
        milestone=milestone,
        note='',
    )


class _ScriptedVerifier:
    def __init__(self, first_effect: str, *, later_effects: tuple[str, ...] = ('view_only',)):
        self.started = Event()
        self.release = Event()
        self.calls: list[dict] = []
        self.first_effect = first_effect
        self.later_effects = later_effects

    def verify_effect(self, *, prompt_text: str, images, cancel):
        self.calls.append(json.loads(prompt_text))
        idx = len(self.calls)
        if idx == 1:
            self.started.set()
            assert self.release.wait(3)
            return _review(self.first_effect, milestone='switch active' if self.first_effect == 'verified_action' else '')
        effect = self.later_effects[min(idx - 2, len(self.later_effects) - 1)]
        return _review(effect)

    def close(self) -> None:
        pass


class _TrackAdvisor(ParallelAdvisor):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.finished = {i: Event() for i in range(2, 8)}

    def _review(self, source, *args):
        try:
            super()._review(source, *args)
        finally:
            if source.index in self.finished:
                self.finished[source.index].set()


def _run_advisor_case(first_effect: str, *, overlapping: bool = True, depletion_at: float | None = None,
                      followup_control: tuple[str, ...] | None = None):
    clock = [0.0]
    ledger = ProgressLedger(None, clock=lambda: clock[0])
    client = _ScriptedVerifier(first_effect, later_effects=('view_only', 'unchanged'))
    advisor = _TrackAdvisor(client, share_image=True, progress=ledger)

    def observe(i: int, controls: tuple[str, ...]) -> str:
        clock[0] = float(i)
        return advisor.consult(
            scope=(1,),
            goal='reach a marker',
            steering=[],
            trace=[],
            live=True,
            controls=controls,
            images=[('frame', 'image/jpeg', str(i))],
            cancel=Event(),
        )

    observe(1, ())
    observe(2, ('e',))
    assert client.started.wait(3)
    if not overlapping:
        client.release.set()
        assert advisor.finished[2].wait(3)
    if depletion_at is not None:
        clock[0] = depletion_at
        ledger.record_depletion(dict(before=1.0, after=0.8))
    observe(3, ('move_relative',))
    client.release.set()
    assert advisor.finished[2].wait(3)
    assert advisor.finished[3].wait(3)
    ctx_after_3 = ledger.context()
    actor_4 = observe(4, followup_control or ())
    ctx_after_4 = None
    if followup_control:
        assert advisor.finished[4].wait(3)
        ctx_after_4 = ledger.context()
    stats = advisor.close()
    assert not stats.get('error'), stats.get('error')
    return ledger, stats, ctx_after_3, actor_4, ctx_after_4


def test_queued_delayed_review_does_not_reemit_verified_action_as_non_progress():
    ledger, stats, ctx, actor, _ = _run_advisor_case('verified_action', overlapping=True)
    assert stats['deferred'] == 1
    assert ctx['last_verified'] == dict(index=2, milestone='switch active')
    assert [e['input_at'] for e in ledger.history] == [2, 2]
    assert 'recent_non_progress' not in ctx
    assert '"recent_non_progress":' not in actor


def test_serial_camera_turn_after_verified_action_remains_independent_camera_only():
    ledger, stats, ctx, actor, _ = _run_advisor_case('verified_action', overlapping=False)
    assert stats['deferred'] == 0
    assert ctx['last_verified'] == dict(index=2, milestone='switch active')
    rnp = ctx['recent_non_progress']
    assert rnp['intervals'] == 1
    assert rnp['obs_range'] == [3, 3]
    assert rnp['control_active_intervals'] == 0
    assert rnp['camera_only_intervals'] == 1
    assert rnp['by_controls'] == [
        dict(controls=['move_relative'], kind='camera_only', effect='view_only', intervals=1, at=[3])
    ]
    assert '"recent_non_progress":' in actor


def test_depletion_between_action_and_delayed_view_blocks_reviving_pre_progress_action():
    ledger, _, ctx3, actor4, ctx4 = _run_advisor_case(
        'unchanged', overlapping=False, depletion_at=2.1, followup_control=('w',),
    )
    assert ledger.depletion[-1]['observed_ms'] == 2100
    assert ledger.history[1]['input_ms'] == 2000
    assert 'recent_non_progress' not in ctx3
    assert '"recent_non_progress":' not in actor4
    # A genuinely new independent action after depletion starts a fresh streak.
    rnp4 = ctx4['recent_non_progress']
    assert rnp4['intervals'] == 1
    assert rnp4['obs_range'] == [4, 4]
    assert rnp4['by_controls'] == [
        dict(controls=['w'], kind='control_active', effect='unchanged', intervals=1, at=[4])
    ]


def test_new_independent_action_after_queued_verified_success_starts_clean_streak():
    _, _, ctx3, _, ctx4 = _run_advisor_case('verified_action', overlapping=True, followup_control=('w',))
    assert 'recent_non_progress' not in ctx3
    rnp4 = ctx4['recent_non_progress']
    assert rnp4['intervals'] == 1
    assert rnp4['obs_range'] == [4, 4]
    assert rnp4['by_controls'] == [
        dict(controls=['w'], kind='control_active', effect='unchanged', intervals=1, at=[4])
    ]


def test_ordinary_delayed_non_progress_still_deduplicates_and_uncertain_never_bridges():
    ledger, stats, ctx, actor, _ = _run_advisor_case('unchanged', overlapping=True)
    assert stats['deferred'] == 1
    rnp = ctx['recent_non_progress']
    assert rnp['intervals'] == 1
    assert rnp['obs_range'] == [3, 3]
    assert rnp['control_active_intervals'] == 1
    assert rnp['view_changes'] == {
        'view_only': 1,
        'camera_turns': 1,
        'last_view_only_at': 3,
        'last_camera_turn_at': 3,
    }
    assert rnp['by_controls'] == [
        dict(controls=['e'], kind='control_active', effect='view_only', intervals=1, at=[3])
    ]
    assert '"recent_non_progress":' in actor


def test_uncredited_revisit_crossing_on_immediate_review_blocks_delayed_non_progress():
    ledger = ProgressLedger(None, prior_landmarks=('hall',))
    ledger.observe((1,), 1, ('f', 'image/jpeg', '1'), (), True)
    p2 = ledger.observe((1,), 2, ('f', 'image/jpeg', '2'), ('e',), True)
    p3 = ledger.observe((1,), 3, ('f', 'image/jpeg', '3'), ('move_relative',), True)
    assert p3.delayed is not None and p3.action.index == 2
    ledger.record(
        p2,
        EffectReview(place='hall', revisit=-1, effect='crossed',
                     goal_progress='neutral', affected_subject='route_or_stage',
                     limitation='', evidence='returned to hall', milestone='', note=''),
    )
    assert ledger.history[-1].get('observed_passage') is True
    assert not ledger.history[-1]['credited']
    ledger.record(p3, _review('view_only'))
    assert 'recent_non_progress' not in ledger.context()
