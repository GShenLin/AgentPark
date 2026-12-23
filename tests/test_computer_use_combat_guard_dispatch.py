"""Clock-advancing mock-writer regressions for same-key attached chunks (R167) and short-lead named Moves (R168)."""
from __future__ import annotations

from types import SimpleNamespace as NS

import pytest

from src.computer_use.fast_actor.live import Decision
from src.computer_use.realtime.action_space import ActionChunk, ChunkAction
from src.computer_use.realtime.directions import STANDARD
from src.computer_use.realtime.drive import Drive
from src.computer_use.realtime.impact import ImpactEvidence, ResponseWindow, TimingProposal
from src.computer_use.realtime.move_clock import Forecast, GuardPlan, Move, Prefix
from src.computer_use.realtime.policy import Box
from tests.test_computer_use_combat_intent_and_retirement import _make_attempt
from tests.test_computer_use_combat_observation import push_drive
from tests.test_computer_use_live_cadence import scheduler_fixture


def _minimal_move(number: int, name: str) -> Move:
    return Move(
        number=number,
        name=name,
        prefixes=[Prefix(source='synthetic', width=4, height=4, lead_ms=160, threshold=0.5, features='00' * 64)],
    )


@pytest.mark.parametrize('explicit_guard', [False, True])
def test_r167_same_key_attached_chunk_and_standby_guard_across_due_window(explicit_guard: bool):
    """R167 P15 (f1713/f1873): w+a travel with shift chunk vs standby guard shift+d across due window via control_epoch."""
    controls = ['w', 'a', 's', 'd', 'shift', 'mouse_right']
    standby = GuardPlan(control='shift', companion='d', hold_ms=180, earliest_ms=180, latest_ms=70, interrupt=True)
    attempt = _make_attempt(STANDARD, controls, standby)
    short = attempt.episode.short
    short.controls = frozenset(controls)
    short.record = lambda *a, **kw: None

    # Synthetic TimingProposal using the 125ms scheduled lead (without claiming the raw proposal itself was 125ms).
    impact_key = '1' * 32
    proposal = TimingProposal(
        evidence=ImpactEvidence(
            key=impact_key,
            response=ResponseWindow(control='shift', companion='d', hold_ms=180, earliest_ms=180, latest_ms=70),
            before=0.90, after=0.72, reaction_ms=95,
        ),
        finding='no_press', anchor_frame=1800, observed_horizon_ms=668,
        target_lead_ms=125, after_anchor_ms=543, next_test='first_trial',
    )

    # Activation at t0 = 1.000s (31565ms); attached shift chunk at +911ms (32476ms) for 729ms (to 33205ms).
    drive = Drive(
        view='pan', keys=['w', 'a'], travel=True,
        chunk=ActionChunk(steps=[ChunkAction(control='shift', at_ms=911, duration_ms=729)]),
    )
    decision = Decision(
        kind='drive',
        summary='traverse with shift chunk' if not explicit_guard else 'traverse with explicit shift+d guard',
        drive=drive,
        guard=standby if explicit_guard else None,
    )
    attempt.commit(decision, 15, None, measuring=False, drive=drive)
    assert short.standby_guard is standby
    if explicit_guard:
        assert short.guard == standby and short.combat_active is True
    else:
        assert short.guard is None and short.combat_active is False and short.allow_experiment is False

    writer, edges, _ = scheduler_fixture()
    writer.scope = NS(max_ms=None, area=Box(x=0, y=0, width=64, height=64), controls=controls)
    writer.short = short
    writer.pending = (15, drive)
    writer.pending_source = (1713, short.combat_active)

    t0 = 1.000
    seq = 1713
    offered = False
    timed_edges: list[tuple[int, str, bool]] = []
    # Advance mock writer clock from activation (0ms) past forecast contact (+2079ms -> +2200ms).
    for step_ms in range(0, 2210, 5):
        ts = t0 + step_ms / 1000.0
        seq += 1
        if not offered and step_ms >= 1453:  # 32976 + 42 - 31565 = 1453ms
            fc = Forecast(None, 1873, 32976, 33644, 0.30, 1.0, False,
                          source='impact', subject=300, impact_key=impact_key)
            short.offer_contact(fc, proposal, 15, t0 + 1.411, writer.control_epoch, age_ms=42)
            offered = True
            seq = max(seq, 1874)
        before = len(edges)
        push_drive(writer, ts, generation=15, seq=seq)
        for key, down in edges[before:]:
            timed_edges.append((step_ms, key, down))

    assert offered is True
    opp = short.opportunities[-1]
    assert opp['impact_key'] == impact_key and opp['frame'] == 1873
    shift_press_ms = [ms for ms, key, down in timed_edges if key == 'shift' and down]
    shift_release_ms = [ms for ms, key, down in timed_edges if key == 'shift' and not down]
    d_press_ms = [ms for ms, key, down in timed_edges if key == 'd' and down]

    if not explicit_guard:
        assert opp['status'] == 'declined' and short.appointment is None
        assert len(shift_press_ms) == 1 and len(shift_release_ms) == 1
        assert d_press_ms == []
        assert ('w', False) not in edges and ('a', False) not in edges
        assert {'w', 'a'}.issubset(writer.down)
    else:
        assert opp['status'] == 'scheduled' and opp['target_ms'] == 125
        # Contact at +2079ms; allowed lead window [earliest=180, latest=70] -> [1899ms, 2009ms].
        window_start, window_end = 2079 - standby.earliest_ms, 2079 - standby.latest_ms
        assert len(shift_press_ms) == 2 and len(d_press_ms) >= 1
        assert window_start <= shift_press_ms[1] <= window_end
        assert window_start <= d_press_ms[0] <= window_end
        timed = [ev for ev in short.history if ev.get('reason') == 'timed_guard' and ev.get('frame') == 1873]
        assert timed and {'shift', 'd'}.issubset(timed[-1]['presses'].keys())


def _run_r168_door_and_move_sequence(
    *, explicit_guard: bool, second_contact_ms: int, reuse_first_move: bool,
):
    """Run the R168 P10 clock (17664ms activation) with real Move.experiment and mock writer ticks."""
    controls = ['w', 'a', 's', 'd', 'e', 'mouse_right']
    standby = GuardPlan(control='mouse_right', hold_ms=260, earliest_ms=200, latest_ms=50, interrupt=False)
    attempt = _make_attempt(STANDARD, controls, standby)
    short = attempt.episode.short
    move_first = _minimal_move(101, 'synthetic_door_a')
    move_second = move_first if reuse_first_move else _minimal_move(102, 'synthetic_door_b')
    short.controls = frozenset(controls)
    short.record = lambda *a, **kw: None

    # Activation at t0 = 1.000s (17664ms): 'e' presses at 17683ms (+19ms), holds 103ms, releases at 17786ms (+122ms).
    drive = Drive(
        view='pan', keys=[], travel=False,
        chunk=ActionChunk(steps=[ChunkAction(control='e', at_ms=19, duration_ms=103)]),
    )
    decision = Decision(
        kind='drive',
        summary='short door interact tap' if not explicit_guard else 'interact with explicit guard',
        drive=drive,
        guard=standby if explicit_guard else None,
    )
    attempt.commit(decision, 10, None, measuring=False, drive=drive)
    assert short.standby_guard is standby
    if explicit_guard:
        assert short.guard == standby and short.combat_active is True
    else:
        assert short.guard is None and short.combat_active is False and short.allow_experiment is False

    writer, edges, _ = scheduler_fixture()
    writer.scope = NS(max_ms=None, area=Box(x=0, y=0, width=64, height=64), controls=controls)
    writer.short = short
    writer.pending = (10, drive)
    writer.pending_source = (954, short.combat_active)

    # Relative to 17664ms activation:
    # - 'e' press +19ms (17683ms), release +122ms (17786ms) -> strictly BEFORE f1024 sample +124ms (17788ms)
    # - f1024: 17788 -> 17955ms (+124 -> +291ms), age=43ms (arrives +167ms, available=124ms)
    # - f1051: 18256 -> second_contact_ms (+592 -> +(second_contact_ms - 17664)ms), age=42ms (arrives +634ms)
    # - 1000ms horizon covers both guard presses and full 260ms holds for 18396ms and 18422ms contacts.
    t0 = 1.000
    seq = 954
    offered_1024 = offered_1051 = False
    timed_edges: list[tuple[int, str, bool]] = []
    for step_ms in range(0, 1001, 1):
        ts = t0 + step_ms / 1000.0
        seq += 1
        if not offered_1024 and step_ms >= 167:
            fc_1024 = Forecast(move_first.number, 1024, 17788, 17955, 0.35, 1.0, False)
            short.offer_contact(fc_1024, move_first, 10, t0 + 0.124, writer.control_epoch, age_ms=43)
            offered_1024 = True
            seq = max(seq, 1025)
        if not offered_1051 and step_ms >= 634:
            fc_1051 = Forecast(move_second.number, 1051, 18256, second_contact_ms, 0.35, 1.0, False)
            short.offer_contact(fc_1051, move_second, 10, t0 + 0.592, writer.control_epoch, age_ms=42)
            offered_1051 = True
            seq = max(seq, 1052)
        before = len(edges)
        push_drive(writer, ts, generation=10, seq=seq)
        for key, down in edges[before:]:
            timed_edges.append((step_ms, key, down))

    assert offered_1024 and offered_1051
    e_press_ms = [ms for ms, key, down in timed_edges if key == 'e' and down]
    e_release_ms = [ms for ms, key, down in timed_edges if key == 'e' and not down]
    assert len(e_press_ms) == 1 and len(e_release_ms) == 1
    assert 19 <= e_press_ms[0] <= 20 and 122 <= e_release_ms[0] < 124
    assert 102 <= e_release_ms[0] - e_press_ms[0] <= 104

    ops = [op for op in short.opportunities if op['frame'] in (1024, 1051)]
    assert len(ops) == 2 and all('impact_key' not in op for op in ops)
    guard_press_ms = [ms for ms, key, down in timed_edges if key == 'mouse_right' and down]
    guard_release_ms = [ms for ms, key, down in timed_edges if key == 'mouse_right' and not down]
    return NS(
        standby=standby, short=short, writer=writer, ops=ops,
        move_first=move_first, move_second=move_second,
        guard_press_ms=guard_press_ms, guard_release_ms=guard_release_ms,
        second_contact_rel_ms=second_contact_ms - 17664,
    )


def _assert_scheduled_windows(res, *, expected_moves: list[int], expected_available: list[int], expected_targets: list[int]):
    assert all(op['status'] == 'scheduled' for op in res.ops)
    assert [op['move'] for op in res.ops] == expected_moves
    assert [op['available_ms'] for op in res.ops] == expected_available
    assert [op['target_ms'] for op in res.ops] == expected_targets
    assert len(res.guard_press_ms) == 2 and len(res.guard_release_ms) == 2
    assert 291 - res.ops[0]['available_ms'] <= res.guard_press_ms[0] <= 291 - res.standby.latest_ms
    c2 = res.second_contact_rel_ms
    assert c2 - res.ops[1]['available_ms'] <= res.guard_press_ms[1] <= c2 - res.standby.latest_ms
    assert res.guard_release_ms[0] < res.guard_press_ms[1]
    assert res.guard_release_ms[1] < 1000 and res.writer.down == set()
    timed = [ev for ev in res.short.history if ev.get('reason') == 'timed_guard' and ev.get('presses')]
    assert [(ev['frame'], ev['move']) for ev in timed] == [(1024, expected_moves[0]), (1051, expected_moves[1])]


@pytest.mark.parametrize('explicit_guard', [False, True])
def test_r168_wooden_door_short_tap_and_named_move_short_lead_across_due_windows(explicit_guard: bool):
    """Recorded R168 P10 (f954): 103ms 'e' tap finishes before f1024; distinct moves 101/102 hit [87, 74] on 18396ms."""
    res = _run_r168_door_and_move_sequence(
        explicit_guard=explicit_guard, second_contact_ms=18396, reuse_first_move=False,
    )
    assert res.move_first.number != res.move_second.number
    assert [op['move'] for op in res.ops] == [101, 102]
    if not explicit_guard:
        assert all(op['status'] == 'declined' for op in res.ops)
        assert res.guard_press_ms == [] and res.guard_release_ms == []
        assert res.writer.down == set()
    else:
        _assert_scheduled_windows(
            res, expected_moves=[101, 102], expected_available=[124, 98], expected_targets=[87, 74],
        )


@pytest.mark.parametrize(
    ('reuse_first_move', 'expected_moves', 'expected_targets'),
    [
        pytest.param(False, [101, 102], [87, 87], id='synthetic_distinct_moves_101_102'),
        pytest.param(True, [101, 101], [87, 68], id='synthetic_reused_move_101_101'),
    ],
)
def test_r168_synthetic_move_history_isolation_distinct_vs_reused_move(
    reuse_first_move: bool, expected_moves: list[int], expected_targets: list[int],
):
    """Pure synthetic controls (second contact 18422ms, both available=124ms): distinct moves stay [87, 87], same move shifts to [87, 68]."""
    res = _run_r168_door_and_move_sequence(
        explicit_guard=True, second_contact_ms=18422, reuse_first_move=reuse_first_move,
    )
    assert (res.move_first.number == res.move_second.number) is reuse_first_move
    _assert_scheduled_windows(
        res, expected_moves=expected_moves, expected_available=[124, 124], expected_targets=expected_targets,
    )
