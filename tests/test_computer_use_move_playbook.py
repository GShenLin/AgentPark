"""Tests for Per-Move Multi-Beat Playbooks, Opener Self-Audit, and Unblocked MotorMemory learning."""
from dataclasses import replace
from threading import Event
from types import SimpleNamespace as NS

from src.computer_use.fast_actor.learning.cue_memory import EntryExample
from src.computer_use.fast_actor.learning.incident_review import IncidentReview, _constrain_incident
from src.computer_use.fast_actor.learning.motor_learning import MotorMemory, outcome
from src.computer_use.fast_actor.learning.opener_audit import audit_opening_skills, demote_harmful_entries
from src.computer_use.fast_actor.learning.recording import Clip, Edge, Sample
from src.computer_use.fast_actor.learning.replay import fingerprint
from src.computer_use.fast_actor.learning.review import Assessment, evidence_constraints
from src.computer_use.fast_actor.live import Decision, live_tool
from src.computer_use.realtime.action_space import ActionChunk, ChunkAction
from src.computer_use.realtime.bar_state import BarReading
from src.computer_use.realtime.chunk_runner import ChunkRunner
from src.computer_use.realtime.drive_contracts import Drive
from src.computer_use.realtime.gauge import GaugeTrigger
from src.computer_use.realtime.move_clock import Forecast, GuardPlan
from src.computer_use.realtime.move_playbook import CounterBeat, CounterProposal
from src.computer_use.realtime.policy import Box
from src.computer_use.realtime.resource_signal import Loss
from src.computer_use.realtime.short_horizon import ShortHorizon
from src.computer_use.realtime.trajectory import Motion
from tests.test_computer_use_move_clock import NOTE, film, setup_guard, trained


def test_per_move_multi_beat_counter_executes_block_then_dodge_and_respects_authorization():
    _, epoch, chunks, f, move = setup_guard()
    short = ShortHorizon(frozenset(), {'mouse_right', 'shift', 'd', 'a'}, None)
    global_guard = GuardPlan(control='a', hold_ms=100, earliest_ms=200, latest_ms=60, interrupt=True)
    short.publish(1, None, guard=global_guard)

    prop = CounterProposal(
        move_id=move.number,
        beats=[
            CounterBeat(control='mouse_right', at_ms=0, hold_ms=160),
            CounterBeat(control='shift', companion='d', at_ms=300, hold_ms=180),
        ],
        earliest_ms=220, latest_ms=60, interrupt=True,
        reason='block charge beat 1 then dodge guard-break follow-up beat 2',
    )
    # Unverified proposal (authorized=False) MUST NOT execute yet — falls back to global guard.
    move.counter = prop.to_move_counter(short.controls, authorized=False)
    short.offer_contact(f, move, 1, 2.0, epoch)
    assert short.opportunities[-1].get('per_move_counter') is None

    # Once Actor authorizes it (authorized=True), ShortHorizon executes the 2-beat playbook!
    move.counter = prop.to_move_counter(short.controls, authorized=True)
    short.appointment = None
    short.offer_contact(f, move, 1, 2.0, epoch)
    assert short.opportunities[-1]['per_move_counter'] is True
    assert short.opportunities[-1]['plan_source'] == 'per_move'
    assert short.opportunities[-1]['beats'] == 2

    due = short.appointment.due
    short.select(NS(seq=20, captured=due, match=NS(generation=1)), epoch, chunks, due, 0.1)
    assert short.history[-1]['per_move_counter'] is True
    assert short.history[-1]['beats'] == 2
    # Beat 0 sampled at due+20ms (wanted control) and physically pressed inside the first-press window:
    assert chunks.active_controls(due + 0.02)[0] == {'mouse_right'}
    chunks.record_press('mouse_right', origin=f'reflex:{chunks.reflex.reason}', reflex=chunks.reflex)
    assert short.history[-1]['primary_presses'].get('mouse_right', 0) >= 1
    # Gap between beats at t=due+0.20s: released cleanly!
    assert chunks.active_controls(due + 0.20)[0] == set()
    # Beat 1 at t=due+0.32s: d + shift dodge fires automatically with 0ms LLM latency!
    assert chunks.active_controls(due + 0.32)[0] == {'d', 'shift'}

    # Negative control: sampling beat 0 without a primary press receipt expires past deadline (no beat 1).
    unpressed_chunks = ChunkRunner()
    short.offer_contact(f, move, 1, 2.0, epoch)
    unpressed_due = short.appointment.due
    short.select(NS(seq=20, captured=unpressed_due, match=NS(generation=1)), epoch, unpressed_chunks, unpressed_due, 0.1)
    assert unpressed_chunks.active_controls(unpressed_due + 0.02)[0] == {'mouse_right'}
    assert short.history[-1]['primary_presses'] == {}
    assert unpressed_chunks.active_controls(unpressed_due + 0.20)[0] == set()
    assert unpressed_chunks.reflex is None and short.history[-1]['state'] == 'expired'
    assert unpressed_chunks.active_controls(unpressed_due + 0.32)[0] == set()
    short.guard_journal.sync_dispatched()
    assert short.opportunities[-1]['pressed'] is False
    assert short.opportunities[-1]['lifecycle'] == 'dispatched_unpressed'

    # Outside combat (defer_guard=True -> guard=None, allow_experiment=False), MoveCounter MUST NOT fire!
    short.publish(2, None, guard=None, allow_experiment=False)
    short.offer_contact(f, move, 2, 3.0, epoch)
    assert short.opportunities[-1]['status'] == 'declined'
    assert short.appointment is None


def test_strict_schemas_include_counter_proposals_and_live_tool_restricts_controls():
    for contract in (IncidentReview, Assessment):
        schema = contract.model_json_schema()
        evidence_constraints({1, 2, 3}, Clip((), (), (), ()))(schema)
        assert set(schema['required']) == set(schema['properties'])
        assert 'counter_proposals' in schema['required']
        cp = schema['$defs']['CounterProposal']
        assert set(cp['required']) == set(cp['properties'])
        cb = schema['$defs']['CounterBeat']
        assert set(cb['required']) == set(cb['properties'])

    inc_schema = IncidentReview.model_json_schema()
    _constrain_incident({1, 2, 3}, Clip((), (), (), ()), {'mouse_right', 'shift', 'd'}, move_ids=[5, 9])(inc_schema)
    assert inc_schema['$defs']['CounterProposal']['properties']['move_id']['enum'] == [5, 9]
    assert inc_schema['$defs']['CounterBeat']['properties']['control']['enum'] == ['d', 'mouse_right', 'shift']

    tool = live_tool(['mouse_right', 'shift', 'd'], learning=True, counter_ids=(5, 9))
    assert tool['parameters']['properties']['adopt_counters']['items']['enum'] == [5, 9]
    dec = Decision(kind='drive', summary='adopt', drive=Drive(view='pan', keys=[]), adopt_counters=[5])
    assert dec.adopt_counters == [5]


def test_opener_audit_detects_harmful_opening_skill_and_demotes_poisoned_entries():
    bar_hi = (BarReading(1, (0, 0, 10, 5), 0.90, 'above'),)
    bar_lo = (BarReading(1, (0, 0, 10, 5), 0.05, 'below'),)
    samples = (
        Sample(1, 1000, 1, b'', 1.0, None, Motion((0.0, 0.0, 1.0), ()), 0, resources=bar_hi),
        Sample(2, 1800, 1, b'', 1.0, None, Motion((0.0, 0.0, 1.0), ()), 0, resources=bar_lo),
        Sample(3, 2600, 1, b'', 0.7, Loss(frame=3, at_ms=2600, confirmed_ms=2620, before=1.0, after=0.7),
               Motion((0.0, 0.0, 1.0), ()), 0, resources=bar_lo),
    )
    edges = (
        Edge(1000, 1, 'w', True, 0, 0),
        Edge(1200, 1, 'q', True, 0, 0),
        Edge(1290, 1, 'q', False, 0, 0),
    )
    clip = Clip(samples, edges, (), ())
    findings = audit_opening_skills(clip, movement_keys={'w'})
    assert len(findings) == 1 and findings[0]['control'] == 'q'
    assert findings[0]['resource_collapse'] is True
    assert findings[0]['losses_within_2800ms'] == 1

    def make_entry(src, steps):
        trigger = GaugeTrigger(region=Box(x=10, y=10, width=100, height=12),
                               action=ActionChunk(steps=steps, repeat=True))
        return EntryExample(width=1280, height=720, source=src, drive=Drive(view='pan', keys=['w'], on_gauge=trigger))

    bad_entry = make_entry('bad', [ChunkAction(control='q', at_ms=1000, duration_ms=90)])
    clean_entry = make_entry('clean', [ChunkAction(control='mouse_left', at_ms=1000, duration_ms=90)])
    entries = [bad_entry, clean_entry]
    demoted = demote_harmful_entries(entries, findings, outcome='defeat')
    assert demoted == ['q']
    assert len(entries) == 1 and entries[0].source == 'clean'
    only_bad = [bad_entry]
    assert demote_harmful_entries(only_bad, findings, outcome='defeat') == ['q']
    assert only_bad == []


def test_motor_outcome_accepts_preempted_handoff_without_upgrading_guard_to_perfect():
    _, _, _, f, move = setup_guard()
    event = dict(
        frame=f.frame, policy=1, reason='timed_guard', move=move.number,
        control='f', companion=None, hold_ms=140, lead_ms=120,
        state='finished', presses={'f': 1},
        bar_deltas={1: 0.0, 2: 0.0}, hp_delta=0.0,
    )
    # Pre-existing base key 'w' releases 30ms after guard onset (<= 40ms preemption handoff).
    edges = (
        Edge(500, 1, 'w', True, 0, 0),
        Edge(720, 1, 'f', True, 0, 0, f.frame),
        Edge(750, 1, 'w', False, 0, 0),
    )
    clip = replace(film(4), forecasts=(f,), trials=(event,), inputs=edges)
    res = outcome(clip, f, NOTE.model_copy(update=dict(move=move.number, outcome='guard')), 840, NS(ms=600), move)
    assert res == 'guard'
    assert move.trials[-1].result == 'guard'


def test_attempt_turn_one_prompt_and_counter_adoption_end_to_end():
    from threading import Condition
    from src.computer_use.fast_actor.advice_contracts import AdviceReceipt
    from src.computer_use.fast_actor.learning.attempt import Attempt
    from src.computer_use.fast_actor.learning.bindings import ControlMemory
    from src.computer_use.fast_actor.learning.contracts import LearningOptions
    from src.computer_use.fast_actor.learning.strategy import Strategy

    _, _, _, _, move = setup_guard()
    strategy = Strategy()
    strategy.detectors.motor.moves.append(move)
    bindings = ControlMemory('sample', None)
    attempt = Attempt(LearningOptions(), strategy, bindings)
    scope = NS(area=NS(width=1280, height=720), controls=['w', 'a', 's', 'd', 'shift', 'mouse_right'])
    attempt.bind(scope)
    prop = CounterProposal(
        move_id=move.number,
        beats=[
            CounterBeat(control='mouse_right', at_ms=0, hold_ms=160),
            CounterBeat(control='shift', companion='d', at_ms=280, hold_ms=180),
        ],
        earliest_ms=220, latest_ms=60, interrupt=True, reason='block then dodge',
    )
    attempt.evidence = NS(snapshot=lambda: NS(target_context=lambda: None))
    attempt.analyst = NS(latest=None, latest_proposals=[], latest_counters=[prop], consult=lambda *a, **kw: strategy.detectors)
    frame = NS(seq=1, captured=10.0)
    engine = NS(condition=Condition(), origin=9.0, scheduler=NS(control_epoch=1))
    advisor = NS(receipt=lambda: AdviceReceipt(decision=1, source=None, revision=0))
    prompt, args = attempt.prompt(frame, engine, advisor, ('img', 'image/jpeg', ''))
    assert 'Proposed per-move multi-beat counter playbooks' in prompt
    assert args['counter_ids'] == (move.number,)

    dec = Decision(kind='drive', summary='adopt playbook', drive=Drive(view='pan', keys=[]), adopt_counters=[move.number])
    drive, branch = attempt.resolve(dec, dec.drive, scope, advisor, None)
    attempt.commit(dec, 1, branch)
    assert strategy.detectors.motor.moves[0].counter is not None
    assert strategy.detectors.motor.moves[0].counter.authorized is True
    assert attempt.episode.clock.moves[move.number].counter.authorized is True


def test_color_onsets_auto_damps_noisy_spam_and_cue_memory_evicts_unhealthy_cues():
    import numpy as np
    from src.computer_use.fast_actor.learning.cue_memory import CueExample, remember_cues
    from src.computer_use.realtime.color_cues import ColorCue, ColorOnsets

    cue = ColorCue(region=Box(x=0, y=0, width=40, height=40), hue=0, tolerance=20,
                   min_saturation=100, min_value=100, rise=0.05, window_ms=150,
                   control='d', hold_ms=400, cooldown_ms=200, priority=12)
    onsets = ColorOnsets([cue], 1.0)
    dark = np.zeros((40, 40, 3), dtype=np.uint8)
    red_small = np.zeros((40, 40, 3), dtype=np.uint8)
    red_small[:8, :20] = (0, 0, 220)  # 10% red patch (above 0.05)

    t = 1.0
    for _ in range(60):
        onsets.observe(dark, now=t)
        t += 0.016
    fires = 0
    for _ in range(8):
        onsets.observe(dark, now=t)
        t += 0.05
        if onsets.observe(red_small, now=t) is not None:
            fires += 1
        t += 0.25
    # After 4 rapid triggers within 4.5s, adaptive damping raises threshold above 0.10 so spam stops!
    assert fires == 4
    diag = onsets.diagnostics()
    assert diag[0]['noisy_spam'] is True
    assert diag[0]['spam_dampings'] >= 1
    assert diag[0]['auto_raised_threshold'] > 0.10

    # Archive hygiene: evicts existing unhealthy cue and refuses to re-archive it.
    examples = [CueExample(width=100, height=100, cue=cue, source='old', frames=[10])]
    published = {1: [cue]}
    events = [dict(policy=1, cue_index=0, frame=70, hue=0, pattern='area', triggered=True, presses={'d': 1})]
    remember_cues(examples, published, events, (100, 100), 'new', diagnostics=diag)
    assert examples == []


def test_color_onsets_carry_bars_preserves_spam_damping_and_standby_rise_cooldown():
    import numpy as np
    from src.computer_use.fast_actor.learning.cue_memory import CueExample, standby_cues_from_examples
    from src.computer_use.realtime.color_cues import ColorCue, ColorOnsets

    cue = ColorCue(region=Box(x=0, y=0, width=40, height=40), hue=0, tolerance=20,
                   min_saturation=100, min_value=100, rise=0.05, window_ms=150,
                   control='d', hold_ms=100, cooldown_ms=400, priority=12)
    other = ColorCue(region=Box(x=0, y=0, width=40, height=40), hue=215, tolerance=20,
                     min_saturation=100, min_value=100, rise=0.05, window_ms=150,
                     control='mouse_right', hold_ms=150, cooldown_ms=900, priority=12)

    # 1) Standby rise cues enforce a minimum 850ms cooldown so they never double-dodge on one flash.
    standby = standby_cues_from_examples(
        [CueExample(width=100, height=100, cue=cue, source='a', frames=[1])],
        (100, 100), {'d'},
    )
    assert len(standby) == 1 and standby[0].cooldown_ms == 850

    # 2) Across policy transitions with modified cue lists, carry_bars preserves fire_times + spam damping.
    dark = np.zeros((40, 40, 3), dtype=np.uint8)
    red_small = np.zeros((40, 40, 3), dtype=np.uint8)
    red_small[:8, :20] = (0, 0, 220)  # 10% red patch
    first = ColorOnsets([cue], 1.0)
    t = 1.0
    for _ in range(3):
        first.observe(dark, now=t)
        t += 0.05
        assert first.observe(red_small, now=t) == 0
        t += 0.30

    # New policy changes cue list (adds `other`), rebuilding ColorOnsets.
    second = ColorOnsets([other, cue], 1.0)
    second.carry_bars(first)
    second.observe(dark, now=t)
    t += 0.05
    # 4th trigger within 4.5s immediately activates adaptive damping on `second`!
    assert second.observe(red_small, now=t) == 1
    assert second.diag.items[1].spam_dampings >= 1
    assert second.effective_limits[1] > 0.10
    # 5th identical noise patch is now suppressed.
    t += 0.30
    second.observe(dark, now=t)
    t += 0.05
    assert second.observe(red_small, now=t) is None


def test_timed_guard_preempts_stale_long_color_cue_tail():
    from src.computer_use.realtime.color_cues import ColorCue

    _, epoch, chunks, f, move = setup_guard()
    short = ShortHorizon(frozenset(), {'mouse_right', 'd', 'shift'}, None)
    short.publish(1, None, guard=GuardPlan(control='mouse_right', hold_ms=180, earliest_ms=220, latest_ms=60, interrupt=True))

    long_cue = ColorCue(region=Box(x=0, y=0, width=40, height=40), hue=0, rise=0.05, window_ms=120,
                        control='d', hold_ms=1200, cooldown_ms=1200, priority=12)
    cue_event = dict(frame=10, control='d', state='active', presses={'d': 1})
    chunks.trigger_reflex(long_cue.response(), 'cue:0:d:rise:area', 2.0, cooldown_ms=1200, cue=long_cue, event=cue_event)
    assert chunks.reflex is not None

    # After 400ms (>= min(350, duration/2)), timed_guard MUST preempt the stale cue tail instead of returning busy!
    short.offer_contact(f, move, 1, 2.35, epoch)
    due = max(2.42, short.appointment.due)
    short.select(NS(seq=25, captured=due, match=NS(generation=1)), epoch, chunks, due, 0.2)
    assert short.history[-1]['state'] == 'active'
    assert short.history[-1]['preempted'] == 'cue:0:d:rise:area'
    assert chunks.active_controls(due + 0.02)[0] == {'mouse_right'}


def test_persistent_route_memory_records_player_revisit_and_survives_archive(tmp_path):
    import numpy as np
    from src.computer_use.fast_actor.learning.archive import Archive
    from src.computer_use.fast_actor.learning.strategy import Strategy
    from src.computer_use.fast_actor.route_memory import RouteMemory, RouteView

    rng = np.random.default_rng(7)
    pixels_a = rng.integers(256, size=(180, 320, 3), dtype=np.uint8)
    pixels_b = rng.integers(256, size=(180, 320, 3), dtype=np.uint8)
    va = RouteView.capture(pixels_a, dict(movement_ms=[], relative_counts=(0, 0)))
    vb = RouteView.capture(pixels_b, dict(movement_ms=[], relative_counts=(0, 0)))

    mem = RouteMemory()
    revisit_event = dict(
        controls=[], measuring=False, live=True, input_at=2, after=2,
        credited=False, observed_passage=True, effect='crossed',
        place='courtyard_stairs', evidence='went down stone stairs toward boss',
        player_assisted=True, attribution='player',
        player_actions=dict(
            pointer_motion_ms=[10, 220], incomplete=False,
            actions=[dict(control='w', at_ms=0, duration_ms=1400, continued=False, held=False),
                     dict(control='d', at_ms=300, duration_ms=400, continued=False, held=False)],
        ),
    )
    assert mem.record(va, vb, revisit_event)
    match, = mem.lookup(va)
    assert match['place'] == 'courtyard_stairs'
    assert match['attribution'] == 'player'
    assert 'movement_ms' not in match and 'relative_counts' not in match
    assert match['player_observed']['keys_ms'][0] == ['w', 1400]
    assert match['player_observed']['pointer_turned'] is True

    # Persist to Journal via Archive and restore into a brand-new RouteMemory!
    strategy = Strategy()
    strategy.routes = mem.export_records(limit=48)
    archive = Archive(tmp_path / 'bindings', 'sample_game')
    archive.save(strategy)
    reloaded = Strategy()
    archive.restore(reloaded)
    mem2 = RouteMemory()
    assert mem2.import_records(reloaded.routes) == 1
    match2, = mem2.lookup(va)
    assert match2['place'] == 'courtyard_stairs'
    assert match2['similarity'] > 0.95
    assert match2['player_observed']['keys_ms'][0] == ['w', 1400]


def test_tactical_actor_wakes_from_empty_travel_proposal_on_enemy_encounter():
    from src.computer_use.fast_actor.learning.tactics import Choice, TacticalActor
    from tests.test_computer_use_teaching import footage

    calls = []

    class TwoPhaseModel:
        def structured_review(self, name, model, instructions, description, *, images, prompt_text, cancel, constrain):
            calls.append(len(calls) + 1)
            if len(calls) == 1:
                return Choice(interaction=None, experiment=None, used_note=False, reason='empty street')
            return Choice(
                interaction=None,
                experiment=dict(binding=1, earliest_ms=220, latest_ms=70, hold_ms=180, interrupt=True),
                used_note=False, reason='enemy engaged',
            )

        def close(self):
            pass

    bindings = NS(context=lambda controls: [['combat', 'f', 'hold', 'block', 'observed', None]])
    actor = TacticalActor(lambda: TwoPhaseModel(), 'defeat boss', NS(fast_note=None), bindings)
    short = ShortHorizon(frozenset(), {'f', 'w'}, lambda *a: None)
    # Travel deferred guard initially; entering a measured combat gauge must re-enable experiment & prompt!
    short.publish(1, None, allow_experiment=False, allow_prompt=False)
    short.entered(frame=2, measuring=True)
    assert short.allow_experiment is True and short.allow_prompt is True

    move = setup_guard()[4]
    episode = NS(short=short, clock=NS(moves={move.number: move}))
    epoch = Event()
    s1 = replace(footage().samples[1], policy=1)
    actor.tick(episode, s1, epoch, Event())
    actor.workers[0].join(2)
    actor.tick(episode, s1, epoch, Event())
    assert actor.proposal is not None and actor.proposal.plan is None

    # Enemy forecast arrives while guard is still unarmed -> TacticalActor MUST wake up on the same epoch!
    short.offer_contact(Forecast(move.number, 5, 300, 650, 0.8, 1.0, False), move, 1, 10.0, epoch)
    assert short.opportunities[-1]['status'] == 'unarmed'
    s2 = replace(s1, frame=6)
    actor.tick(episode, s2, epoch, Event())
    assert len(actor.workers) == 1
    actor.workers[0].join(2)
    actor.tick(episode, s2, epoch, Event())
    assert actor.proposal.plan is not None and actor.proposal.plan.control == 'f'
    actor.close()


def test_review_episode_retries_compact_filmstrip_on_curl_timeout():
    from src.computer_use.fast_actor.learning.review import Assessment, review_episode
    from src.providers.curl_transport import CurlTransportTimeout

    raw = film(32)
    clip = replace(raw, samples=tuple(replace(s, motion=Motion((0.0, 0.0, 1.0), ())) for s in raw.samples))
    seen_image_counts = []

    class FlakyClient:
        def structured_review(self, name, result_type, instructions, description, *, images, prompt_text, cancel, constrain, validate=None):
            seen_image_counts.append(len(images))
            if len(seen_image_counts) == 1:
                raise CurlTransportTimeout('simulated curl=28 timeout', phase='request')
            result = Assessment.model_validate(dict(
                outcome='defeat',
                evidence_frame=clip.samples[0].frame,
                terminal_evidence=dict(
                    state='visible_defeat',
                    source='displayed_frame',
                    frame=clip.samples[0].frame,
                    visible_fact='visible defeat screen shown on frame',
                ),
                evidence='timed out once then succeeded',
                hypothesis='test retry',
                uncertainty='none',
                encounters=[],
                change='try new tactic',
                plan=dict(objective='beat boss', tactic='block', verify='boss defeated', abandon_if='stuck'),
                resume=True,
                designs=[],
                public_question=None,
                renewal=dict(basis='new_tactic', replaces=None, difference='retry'),
                false_alarms=[],
                strikes=[],
                counter_proposals=[],
            ))
            if validate is not None:
                validate(result)
            return result

    res = review_episode(FlakyClient(), clip, dict(goal='test'), {}, Event(), controls=['mouse_right'], move_ids=[1])
    assert len(seen_image_counts) == 2
    assert seen_image_counts[1] <= 14
    assert res.outcome == 'defeat'


def test_structured_review_self_corrects_undisplayed_frame_citation():
    import json
    from src.computer_use.fast_actor.learning.review import Assessment, review_episode
    from src.computer_use.fast_actor.vision_client import OpenAIResponsesFastVisionClient

    raw = film(12)
    clip = replace(raw, samples=tuple(replace(s, motion=Motion((0.0, 0.0, 1.0), ())) for s in raw.samples))
    valid_frame = clip.samples[0].frame
    invalid_frame = 999999
    prompts_seen: list[str] = []

    client = OpenAIResponsesFastVisionClient.__new__(OpenAIResponsesFastVisionClient)

    def fake_request_function(*, instructions, tool, prompt_text, images, cancel):
        prompts_seen.append(prompt_text)
        chosen_frame = invalid_frame if len(prompts_seen) == 1 else valid_frame
        return json.dumps(dict(
            outcome='defeat',
            evidence_frame=chosen_frame,
            terminal_evidence=dict(
                state='visible_defeat',
                source='displayed_frame',
                frame=valid_frame,
                visible_fact='visible defeat state shown on displayed frame',
            ),
            evidence='grounded on retry',
            hypothesis='test citation retry',
            uncertainty='none',
            encounters=[],
            change='try a new timing window',
            plan=dict(objective='beat boss', tactic='parry', verify='boss defeated', abandon_if='stuck'),
            resume=True,
            designs=[],
            public_question=None,
            renewal=dict(basis='new_tactic', replaces=None, difference='retry'),
            false_alarms=[],
            strikes=[],
            counter_proposals=[],
        ))

    client._request_function = fake_request_function
    res = review_episode(client, clip, dict(goal='test'), {}, Event(), controls=['mouse_right'], move_ids=[1])
    assert len(prompts_seen) == 2
    assert 'Invalid=[999999]' in prompts_seen[1]
    assert 'ONLY use displayed_frame_ids=' in prompts_seen[1]
    assert res.evidence_frame == valid_frame


def test_structured_review_retries_on_missing_tool_call_visual_response_error():
    import json
    from src.computer_use.fast_actor.learning.review import review_episode
    from src.computer_use.fast_actor.vision_client import OpenAIResponsesFastVisionClient
    from src.computer_use.fast_actor.vision_response import VisualResponseError

    raw = film(10)
    clip = replace(raw, samples=tuple(replace(s, motion=Motion((0.0, 0.0, 1.0), ())) for s in raw.samples))
    valid_frame = clip.samples[0].frame
    prompts_seen: list[str] = []

    client = OpenAIResponsesFastVisionClient.__new__(OpenAIResponsesFastVisionClient)

    def fake_request_function(*, instructions, tool, prompt_text, images, cancel):
        prompts_seen.append(prompt_text)
        if len(prompts_seen) == 1:
            raise VisualResponseError("Expected function debrief_episode in ChatCompletions response, got None.")
        return json.dumps(dict(
            outcome='defeat',
            evidence_frame=valid_frame,
            terminal_evidence=dict(
                state='visible_defeat',
                source='displayed_frame',
                frame=valid_frame,
                visible_fact='visible defeat state shown on displayed frame',
            ),
            evidence='called tool on retry',
            hypothesis='test tool retry',
            uncertainty='none',
            encounters=[],
            change='adjust guard window',
            plan=dict(objective='beat boss', tactic='parry', verify='boss defeated', abandon_if='stuck'),
            resume=True,
            designs=[],
            public_question=None,
            renewal=dict(basis='new_tactic', replaces=None, difference='retry'),
            false_alarms=[],
            strikes=[],
            counter_proposals=[],
        ))

    client._request_function = fake_request_function
    res = review_episode(client, clip, dict(goal='test'), {}, Event(), controls=['mouse_right'], move_ids=[1])
    assert len(prompts_seen) == 2
    assert 'Call ONLY the "debrief_episode" function tool' in prompts_seen[1]
    assert res.evidence_frame == valid_frame


def test_route_memory_yaw_tolerant_lookup_reports_turn_direction():
    import numpy as np
    from src.computer_use.fast_actor.route_memory import RouteMemory, RouteView

    # Build a rich textured image and shift it right by 48px (+3 of 20 columns -> landmark is to the right!).
    rng = np.random.default_rng(19)
    base = rng.integers(0, 256, size=(180, 320, 3), dtype=np.uint8)
    shifted_right = np.roll(base, 48, axis=1)
    shifted_right[:, :48] = rng.integers(0, 256, size=(180, 48, 3), dtype=np.uint8)

    va = RouteView.capture(base, dict(movement_ms=[('w', 0, 1000)], relative_counts=(0, 0)))
    vb = RouteView.capture(rng.integers(0, 256, size=(180, 320, 3), dtype=np.uint8),
                           dict(movement_ms=[('w', 0, 1000)], relative_counts=(0, 0)))
    vc = RouteView.capture(shifted_right, dict(movement_ms=[], relative_counts=(0, 0)))

    mem = RouteMemory()
    ev = dict(controls=['w'], measuring=False, live=True, input_at=2, after=2,
              credited=True, effect='crossed', place='gate', evidence='passed gate')
    assert mem.record(va, vb, ev)
    match, = mem.lookup(vc)
    assert match['place'] == 'gate'
    assert match['turn_to_align'] == 'right'
    assert match['camera_align_x'] > 0


def test_visual_breadcrumb_trail_records_multi_hop_persists_and_guides_yaw(tmp_path):
    import numpy as np
    from src.computer_use.fast_actor.learning.archive import Archive
    from src.computer_use.fast_actor.learning.strategy import Strategy
    from src.computer_use.fast_actor.route_memory import view_signature
    from src.computer_use.fast_actor.route_trail import TrailMemory, TrailRecorder

    rng = np.random.default_rng(42)
    f0 = rng.integers(0, 256, size=(180, 320, 3), dtype=np.uint8)
    f1 = rng.integers(0, 256, size=(180, 320, 3), dtype=np.uint8)
    f2 = rng.integers(0, 256, size=(180, 320, 3), dtype=np.uint8)
    edges = (
        Edge(100, 1, 'w', True, 0, 0),
        Edge(2200, 1, 'move_relative', False, 180, 0),
        Edge(4500, 1, 'd', True, 0, 0),
        Edge(5200, 1, 'd', False, 0, 0),
    )

    rec = TrailRecorder()
    assert rec.observe(f0, 0, edges, None, in_combat=False) is None
    # Identical frame should be ignored (standing still / wall push).
    assert rec.observe(f0, 2000, edges, None, in_combat=False) is None
    assert rec.observe(f1, 2100, edges, None, in_combat=False) is None
    assert rec.observe(f2, 4200, edges, None, in_combat=False) is None
    # Entering combat commits the 3-step breadcrumb trail automatically!
    committed = rec.observe(f2, 6000, edges, None, in_combat=True)
    assert committed is not None
    assert committed.destination == 'combat_encounter'
    assert len(committed.steps) == 3
    assert committed.steps[0].next_keys_ms[0][0] == 'w'

    # Persist through Journal & Archive and reload in a brand-new TrailMemory.
    strategy = Strategy()
    strategy.trails = [committed]
    archive = Archive(tmp_path / 'bindings', 'trail_game')
    archive.save(strategy)
    reloaded = Strategy()
    archive.restore(reloaded)
    tmem = TrailMemory(reloaded.trails)

    # Shift waypoint f1 horizontally by +48px -> should match step 2/3 with turn_to_align='right'!
    shifted = np.roll(f1, 48, axis=1)
    shifted[:, :48] = rng.integers(0, 256, size=(180, 48, 3), dtype=np.uint8)
    hits = tmem.lookup(view_signature(shifted))
    assert len(hits) == 1
    assert hits[0]['destination'] == 'combat_encounter'
    assert hits[0]['step'] == '2/3'
    assert hits[0]['remaining_hops'] == 1
    assert hits[0]['turn_to_align'] == 'right'
    assert hits[0]['camera_align_x'] > 0

    # Also verify wake_on_damage unlocks defer_guard even when on_loss is None.
    short = ShortHorizon(frozenset(), {'mouse_right', 'w'}, lambda *a: None)
    short.publish(1, None, allow_experiment=False, allow_prompt=False)
    short.wake_on_damage(1)
    assert short.allow_experiment is True and short.allow_prompt is True


def test_stuck_detection_ignores_running_in_place_center_avatar():
    import numpy as np
    from src.computer_use.realtime.camera_servo import CombatTelemetryAnalyzer

    t = 1.0
    analyzer = CombatTelemetryAnalyzer(stuck_detection=True, threat_detection=False, clock=lambda: t)
    rng = np.random.default_rng(11)
    bg = rng.integers(0, 256, size=(108, 192, 3), dtype=np.uint8)
    stuck_seen = False
    for step in range(12):
        frame = bg.copy()
        # Violently thrash the lower-center third-person avatar region while the world background is frozen!
        frame[40:100, 64:128] = rng.integers(0, 256, size=(60, 64, 3), dtype=np.uint8)
        reading = analyzer.observe_frame(frame, moving=True)
        if reading.stuck:
            stuck_seen = True
        t += 0.08
    assert stuck_seen is True


def test_sustained_forward_hold_stops_on_stillness_and_wakes_actor_urgently():
    from src.computer_use.realtime.drive import DriveMatch
    from src.computer_use.realtime.policy import Signal, Tuning
    from tests.test_computer_use_continuous_travel import scheduler_fixture

    writer, events, tick = scheduler_fixture()
    writer.pending = 1, Drive(view='pan', keys=['w'], keys_ms=3000)
    tick(1.0)
    assert writer.down == {'w'}
    review_event = writer.visual.review
    match = DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=1, offset=None, stuck=True)
    writer.clock = lambda: 1.6
    writer.tick(Signal(revision=1, seq=1600, captured=1.6, arrived=1.6, since=1.0, streak=2, match=match, controls=()),
                1, Tuning(), lambda: False)
    assert writer.down == set()
    assert writer.stats()['stillness_stops'] == 1
    assert review_event.is_set()
    assert writer.visual.history[-1]['kind'] == 'stillness'
    assert writer.visual.history[-1]['urgent'] is True
    assert writer.visual.history[-1]['refresh_review'] is True


def test_trail_records_camera_turn_direction_and_route_memory_computes_bfs_path():
    import numpy as np
    from src.computer_use.fast_actor.route_memory import RouteMemory, RouteView
    from src.computer_use.fast_actor.route_trail import TrailMemory, TrailRecorder

    rng = np.random.default_rng(99)
    f0 = rng.integers(0, 256, size=(180, 320, 3), dtype=np.uint8)
    f1 = rng.integers(0, 256, size=(180, 320, 3), dtype=np.uint8)
    edges = (Edge(100, 1, 'w', True, 0, 0),)

    rec = TrailRecorder()
    rec.observe(f0, 0, edges, None, in_combat=False)
    # Negative RANSAC camera[0] means background shifted left -> camera turned RIGHT!
    rec.observe_camera(-0.20)
    rec.observe_camera(-0.18)
    rec.observe(f1, 2100, edges, None, in_combat=False)
    trail = rec.observe(f1, 4000, edges, None, in_combat=True)
    assert trail is not None
    assert trail.steps[0].turn_dir == 'right'
    assert trail.steps[0].camera_turn_vp >= 0.35
    hit = TrailMemory([trail]).lookup(RouteView.capture(f0, dict(movement_ms=[], relative_counts=(0, 0))).signature)[0]
    assert hit['then_turn'] == 'right'

    mem = RouteMemory()
    va = RouteView.capture(f0, dict(movement_ms=[('w', 0, 1000)], relative_counts=(0, 0)))
    vb = RouteView.capture(f1, dict(movement_ms=[('w', 0, 1000)], relative_counts=(0, 0)))
    for frm, to, out, ev_txt in (
        ('shrine', 'stairs', 'crossed', 'up wide stairs'),
        ('stairs', 'street', 'crossed', 'down to red silk street'),
        ('street', 'boss_arena', 'crossed', 'through twin gong gate'),
        ('shrine', 'wall_corner', 'obstructed', 'blocked by wooden cart'),
    ):
        assert mem.record(va, vb, dict(
            controls=['w'], measuring=False, live=True, input_at=2, after=2,
            credited=(out == 'crossed'), effect=out, from_place=frm, place=to, evidence=ev_txt,
        ))
    guide = mem.path_guidance('shrine')
    assert guide['path'] == ['shrine', 'stairs', 'street', 'boss_arena']
    assert guide['next_hop']['to_place'] == 'stairs'
    assert guide['avoid_obstructed'] == ['blocked by wooden cart']


def test_encounter_ordering_error_is_actionable_and_structured_review_self_corrects():
    import json
    from src.computer_use.fast_actor.learning.contracts import Encounter
    from src.computer_use.fast_actor.vision_client import OpenAIResponsesFastVisionClient

    class FakeClient(OpenAIResponsesFastVisionClient):
        def __init__(self):
            self.prompts = []
            self.calls = 0

        def _request_function(self, *, instructions, tool, prompt_text, images, cancel):
            self.prompts.append(prompt_text)
            self.calls += 1
            if self.calls == 1:
                return json.dumps(dict(
                    actor='boss', first=3663, last=3663,
                    sequence='overhead swing', result='contact', confidence='clear',
                ))
            return json.dumps(dict(
                actor='boss', first=3605, last=3663,
                sequence='overhead swing', result='contact', confidence='clear',
            ))

    client = FakeClient()
    result = client.structured_review(
        'test_encounter', Encounter, 'inst', 'desc', prompt_text='base', images=[], cancel=None,
    )
    assert client.calls == 2
    assert result.first == 3605 and result.last == 3663
    assert 'got first=3663, last=3663; MUST satisfy first < last' in client.prompts[1]

    # evidence_constraints enforces strictly ordered (first < last) Encounter frame pairs in the schema.
    from jsonschema import Draft202012Validator
    from src.computer_use.fast_actor.learning.recording_types import Clip
    from src.computer_use.fast_actor.learning.review import Assessment, evidence_constraints

    clip = Clip((), (), (), ())
    schema = Assessment.model_json_schema()
    evidence_constraints({100, 200, 300}, clip)(schema)
    enc_def = schema['$defs']['Encounter']
    branches = enc_def['anyOf']
    allowed_pairs = set()
    for branch in branches:
        first_vals = branch['properties']['first']['enum']
        last_vals = branch['properties']['last']['enum']
        assert first_vals and last_vals and max(first_vals) < min(last_vals)
        for first_val in first_vals:
            for last_val in last_vals:
                assert (first_val, last_val) not in allowed_pairs
                allowed_pairs.add((first_val, last_val))
    assert allowed_pairs == {(100, 200), (100, 300), (200, 300)}

    enc_validator = Draft202012Validator({'$defs': schema['$defs'], '$ref': '#/$defs/Encounter'})
    for first_val in (100, 200, 300):
        for last_val in (100, 200, 300):
            sample = dict(
                actor='boss', first=first_val, last=last_val,
                sequence='overhead swing', result='contact', confidence='clear',
            )
            assert enc_validator.is_valid(sample) is (first_val < last_val)

    single_schema = Assessment.model_json_schema()
    evidence_constraints({100}, clip)(single_schema)
    assert single_schema['properties']['encounters']['maxItems'] == 0


def test_color_cue_auto_mutes_persistent_spam_coalesces_self_retrigger_and_evicts_from_events():
    import numpy as np
    from src.computer_use.fast_actor.learning.cue_memory import (
        CueExample, remember_cues, standby_cues_from_examples,
    )
    from src.computer_use.realtime.chunk_runner import ChunkRunner
    from src.computer_use.realtime.color_cues import ColorCue, ColorOnsets

    cue = ColorCue(
        region=Box(x=10, y=10, width=40, height=40), hue=215, tolerance=22,
        min_saturation=48, min_value=120, rise=0.02, window_ms=150,
        control='mouse_right', hold_ms=1250, cooldown_ms=400, priority=9,
    )
    shifted = cue.model_copy(update={'region': Box(x=16, y=12, width=42, height=42)})

    # 1) Standby rise cues enforce cooldown_ms >= max(850, hold_ms).
    standby = standby_cues_from_examples(
        [CueExample(width=100, height=100, cue=cue, source='s', frames=[1])],
        (100, 100), {'mouse_right'},
    )
    assert standby[0].cooldown_ms == 1250

    # 2) ChunkRunner coalesces instead of self-interrupting an active ColorCue hold.
    runner = ChunkRunner()
    ev1 = dict(frame=10, presses={})
    ev2 = dict(frame=35, presses={})
    assert runner.trigger_reflex(cue.response(), 'cue:215', 1.0, cooldown_ms=400, cue=cue, event=ev1) is True
    assert runner.trigger_reflex(cue.response(), 'cue:215', 1.5, cooldown_ms=400, cue=cue, event=ev2) is False
    assert ev2['state'] == 'coalesced'

    # 3) Repeated spam bursts escalate and auto-mute (effective_limits > 1.0), carrying across shifted regions.
    dark = np.zeros((70, 70, 3), dtype=np.uint8)
    blue = np.zeros((70, 70, 3), dtype=np.uint8)
    blue[15:45, 15:45] = (230, 150, 40)  # BGR bright blue (~hue 215)
    onsets = ColorOnsets([cue], 1.0)
    t = 1.0
    for _ in range(60):
        onsets.observe(dark, now=t)
        t += 0.016
    # Drive 3 successive spam bursts with growing intensity so spam_dampings reaches 3 (auto-mute).
    for size in (6, 14, 28):
        patch = np.zeros((70, 70, 3), dtype=np.uint8)
        patch[15:15 + size, 15:15 + size] = (230, 150, 40)
        for _ in range(4):
            onsets.observe(dark, now=t)
            t += 0.05
            onsets.observe(patch, now=t)
            t += 0.20
    assert onsets.diag.items[0].spam_dampings >= 3
    assert onsets.effective_limits[0] > 1.0

    # Shifted overlapping region inherits muted effective_limit via carry_bars.
    next_onsets = ColorOnsets([shifted], 1.0)
    next_onsets.carry_bars(onsets)
    assert next_onsets.effective_limits[0] > 1.0
    next_onsets.observe(dark, now=t)
    t += 0.05
    assert next_onsets.observe(blue, now=t) is None

    # 4) remember_cues evicts & refuses to archive cues marked spam_damped in round events even if final diagnostics are empty.
    examples = [CueExample(width=100, height=100, cue=shifted, source='old', frames=[10])]
    events = [dict(
        policy=1, cue_index=0, frame=70, hue=215, pattern='area', control='mouse_right',
        region=(10, 10, 40, 40), triggered=True, presses={'mouse_right': 1}, spam_damped=True,
    )]
    remember_cues(examples, {1: [cue]}, events, (100, 100), 'new', diagnostics=())
    assert examples == []


def test_active_combat_drive_does_not_trigger_stillness_interruption():
    from src.computer_use.realtime.action_space import ActionChunk, ChunkAction
    from src.computer_use.realtime.drive import DriveMatch
    from src.computer_use.realtime.policy import Signal, Tuning
    from tests.test_computer_use_continuous_travel import scheduler_fixture

    writer, events, tick = scheduler_fixture()
    combat_chunk = ActionChunk(steps=[ChunkAction(control='mouse_left', duration_ms=100, at_ms=0)], repeat=True)
    # Even if travel=True is left on alongside an active combat chunk, stillness must NEVER fire or block timed_guard.
    writer.pending = 1, Drive(view='pan', keys=['w'], travel=True, chunk=combat_chunk)
    tick(1.0)
    review_event = writer.visual.review
    review_event.clear()
    match = DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=1, offset=None, stuck=True)
    writer.clock = lambda: 1.6
    writer.tick(Signal(revision=1, seq=1600, captured=1.6, arrived=1.6, since=1.0, streak=2, match=match, controls=()),
                1, Tuning(), lambda: False)
    assert writer.stats()['stillness_stops'] == 0
    assert not review_event.is_set()
    assert 'w' in writer.down
