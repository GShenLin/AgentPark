"""Unit and integration tests for directional merge arbitration in realtime control resolution."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from src.computer_use.realtime.action_space import ActionChunk, ChunkAction
from src.computer_use.realtime.directions import Directions, STANDARD
from src.computer_use.realtime.drive import DriveScheduler
from src.computer_use.realtime.drive_contracts import (
    Drive,
    DriveMatch,
    FACING_ALIGN_HOLD_SEC,
    resolve_wanted_controls,
)
from src.computer_use.realtime.policy import Box, Signal, Tuning
from src.computer_use.realtime.short_horizon import ShortHorizon


def _resolve(d: Drive, **overrides) -> tuple[list[str], float]:
    params = dict(
        button=None,
        chunk_controls=set(),
        suppress_move=False,
        found=False,
        is_reflex_chunk=False,
        down=set(),
        scope_controls=(),
        yaw_since_move=0.0,
        facing_align_until=0.0,
        next_press=0.0,
        release_at=0.0,
        now=1.0,
        match=None,
        keys_expired=False,
        directions=STANDARD,
        automatic_steps=True,
        origins=None,
    )
    params.update(overrides)
    return resolve_wanted_controls(d, **params)


def _assert_no_opposing(wanted: list[str], directions: Directions) -> None:
    active = set(wanted)
    for a, b in directions.opposing:
        assert not ({a, b} <= active), f'Opposing pair {(a, b)} emitted simultaneously in {wanted!r}'


@pytest.mark.parametrize(
    ('directions', 'policy_key', 'other_key', 'chunk_dir', 'companion'),
    [
        (STANDARD, 'w', 'shift', 's', 'space'),
        (STANDARD, 's', 'f', 'w', 'space'),
        (STANDARD, 'a', 'shift', 'd', 'space'),
        (STANDARD, 'd', 'e', 'a', 'mouse_right'),
        (Directions('z', 's', 'q', 'd'), 'z', 'shift', 's', 'space'),
        (Directions('z', 's', 'q', 'd'), 'q', 'f', 'd', 'space'),
        (Directions('i', 'k', 'j', 'l'), 'i', 'e', 'k', 'u'),
        (Directions('i', 'k', 'j', 'l'), 'j', 'e', 'l', 'u'),
        (Directions('up', 'down', 'left', 'right'), 'up', 'shift', 'down', 'space'),
        (Directions(forward='i', backward='k'), 'i', 'e', 'k', 'u'),
    ],
)
@pytest.mark.parametrize('is_reflex_chunk', [True, False])
def test_opposing_chunk_preempts_only_conflicting_policy_direction(
    directions: Directions,
    policy_key: str,
    other_key: str,
    chunk_dir: str,
    companion: str,
    is_reflex_chunk: bool,
):
    drive = Drive.model_validate(dict(view='pan', keys=[policy_key, other_key]), context=dict(directions=directions))
    origins: dict[str, str] = {}
    wanted, _ = _resolve(
        drive, chunk_controls={chunk_dir, companion}, suppress_move=False,
        is_reflex_chunk=is_reflex_chunk, directions=directions, origins=origins,
    )
    _assert_no_opposing(wanted, directions)
    assert policy_key not in wanted
    assert set(wanted) == {other_key, chunk_dir, companion}
    assert origins == {other_key: 'keys', chunk_dir: 'chunk', companion: 'chunk'}


@pytest.mark.parametrize('directions', [STANDARD, Directions('i', 'k', 'j', 'l'), Directions('z', 's', 'q', 'd')])
def test_preserves_diagonals_shared_same_direction_and_non_movement_keys(directions: Directions):
    f, b, l, r = directions.forward, directions.backward, directions.left, directions.right
    drive_diag = Drive.model_validate(dict(view='pan', keys=[f, 'shift']), context=dict(directions=directions))
    origins: dict[str, str] = {}
    wanted, _ = _resolve(drive_diag, chunk_controls={l, 'space'}, is_reflex_chunk=True, directions=directions, origins=origins)
    _assert_no_opposing(wanted, directions)
    assert set(wanted) == {f, 'shift', l, 'space'}
    assert origins == {f: 'keys', 'shift': 'keys', l: 'chunk', 'space': 'chunk'}

    # Partial conflict: forward/backward conflicts while perpendicular left stays diagonal.
    drive_partial = Drive.model_validate(dict(view='pan', keys=[f, l, 'shift']), context=dict(directions=directions))
    origins = {}
    wanted, _ = _resolve(drive_partial, chunk_controls={b, 'space'}, is_reflex_chunk=True, directions=directions, origins=origins)
    _assert_no_opposing(wanted, directions)
    assert f not in wanted and set(wanted) == {l, 'shift', b, 'space'}
    assert origins == {l: 'keys', 'shift': 'keys', b: 'chunk', 'space': 'chunk'}

    # Same-direction sharing on one axis while opposing on the other axis.
    origins = {}
    wanted, _ = _resolve(drive_partial, chunk_controls={b, l, 'space'}, is_reflex_chunk=True, directions=directions, origins=origins)
    _assert_no_opposing(wanted, directions)
    assert f not in wanted and set(wanted) == {l, 'shift', b, 'space'}
    assert origins == {l: 'shared', 'shift': 'keys', b: 'chunk', 'space': 'chunk'}

    # Double-axis conflict drops both opposing policy axes while keeping non-movement keys.
    origins = {}
    wanted, _ = _resolve(drive_partial, chunk_controls={b, r, 'space'}, is_reflex_chunk=False, directions=directions, origins=origins)
    _assert_no_opposing(wanted, directions)
    assert set(wanted) == {'shift', b, r, 'space'}
    assert origins == {'shift': 'keys', b: 'chunk', r: 'chunk', 'space': 'chunk'}


def test_automatic_obstacle_sidestep_respects_normal_chunks_and_reflex_boundary():
    directions = Directions('i', 'k', 'j', 'l')
    drive = Drive.model_validate(dict(view='pan', keys=['i']), context=dict(directions=directions))
    stuck = DriveMatch(1.0, 50, 50, 1.0, 1.0, 1, 0.2, stuck=True)
    scope = ('i', 'k', 'j', 'l', 'space', 'mouse_left')

    # Normal non-movement chunk: automatic sidestep ('l') still assists stuck forward run.
    origins: dict[str, str] = {}
    wanted, _ = _resolve(drive, chunk_controls={'mouse_left'}, is_reflex_chunk=False,
                         scope_controls=scope, match=stuck, directions=directions, origins=origins)
    _assert_no_opposing(wanted, directions)
    assert set(wanted) == {'i', 'l', 'mouse_left'}
    assert origins == {'i': 'keys', 'l': 'automatic', 'mouse_left': 'chunk'}

    # Normal chunk with opposing lateral direction ('j'): sidestep must NOT inject opposing 'l'.
    origins = {}
    wanted, _ = _resolve(drive, chunk_controls={'j'}, is_reflex_chunk=False,
                         scope_controls=scope, match=stuck, directions=directions, origins=origins)
    _assert_no_opposing(wanted, directions)
    assert set(wanted) == {'i', 'j'} and origins == {'i': 'keys', 'j': 'chunk'}

    # Normal chunk with backward ('k'): forward ('i') yields to 'k', so sidestep ('l') must NOT fire.
    origins = {}
    wanted, _ = _resolve(drive, chunk_controls={'k'}, is_reflex_chunk=False,
                         scope_controls=scope, match=stuck, directions=directions, origins=origins)
    _assert_no_opposing(wanted, directions)
    assert wanted == ['k'] and origins == {'k': 'chunk'}

    # Reflex takeover (even with non-movement control): automatic sidestep is suppressed, explicit keys stay.
    origins = {}
    wanted, _ = _resolve(drive, chunk_controls={'space'}, is_reflex_chunk=True,
                         scope_controls=scope, match=stuck, directions=directions, origins=origins)
    assert wanted == ['i', 'space'] and origins == {'i': 'keys', 'space': 'chunk'}


def test_automatic_facing_align_respects_normal_chunks_and_reflex_boundary():
    directions = Directions('i', 'k', 'j', 'l')
    drive = Drive.model_validate(
        dict(view='track', keys=[], target=Box(x=20, y=20, width=20, height=20), button='mouse_left'),
        context=dict(directions=directions),
    )
    scope = ('i', 'k', 'j', 'l', 'q', 'mouse_left', 'move_relative')

    # Non-movement normal chunk: facing alignment still emits forward ('i') and advances deadline.
    origins: dict[str, str] = {}
    wanted, until = _resolve(drive, button='mouse_left', chunk_controls={'q'}, found=True,
                             is_reflex_chunk=False, scope_controls=scope, next_press=1.0, now=1.0,
                             directions=directions, origins=origins)
    assert set(wanted) == {'i', 'q', 'mouse_left'}
    assert origins == {'i': 'automatic', 'q': 'chunk', 'mouse_left': 'button'}
    assert until >= 1.0 + FACING_ALIGN_HOLD_SEC - 1e-6

    # Normal chunk with backward ('k'): must NOT emit forward ('i') or extend facing_align_until.
    origins = {}
    wanted, until_back = _resolve(drive, button='mouse_left', chunk_controls={'k'}, found=True,
                                  is_reflex_chunk=False, scope_controls=scope, next_press=1.0, now=1.0,
                                  directions=directions, origins=origins)
    _assert_no_opposing(wanted, directions)
    assert 'i' not in wanted and set(wanted) == {'k', 'mouse_left'}
    assert origins == {'k': 'chunk', 'mouse_left': 'button'} and until_back == 0.0

    # Normal chunk with forward ('i'): keeps clean 'chunk' attribution instead of 'shared' with automatic.
    origins = {}
    wanted, until_fwd = _resolve(drive, button='mouse_left', chunk_controls={'i'}, found=True,
                                 is_reflex_chunk=False, scope_controls=scope, next_press=1.0, now=1.0,
                                 directions=directions, origins=origins)
    assert set(wanted) == {'i', 'mouse_left'}
    assert origins == {'i': 'chunk', 'mouse_left': 'button'} and until_fwd == 0.0

    # Reflex takeover (even with non-movement control): automatic facing align is suppressed.
    origins = {}
    wanted, until_reflex = _resolve(drive, button='mouse_left', chunk_controls={'q'}, found=True,
                                    is_reflex_chunk=True, scope_controls=scope, next_press=1.0, now=1.0,
                                    directions=directions, origins=origins)
    assert 'i' not in wanted and set(wanted) == {'q', 'mouse_left'}
    assert origins == {'q': 'chunk', 'mouse_left': 'button'} and until_reflex == 0.0


def test_self_contradictory_and_empty_or_remapped_button_boundaries():
    directions = Directions('z', 's', 'q', 'd')
    # Constructed with default STANDARD context, then resolved under remapped AZERTY directions.
    drive = Drive(view='pan', keys=['z', 's', 'q'])

    origins: dict[str, str] = {}
    wanted, _ = _resolve(drive, directions=directions, origins=origins)
    _assert_no_opposing(wanted, directions)
    assert wanted == ['q'] and origins == {'q': 'keys'}

    # Non-contradictory chunk ('s') wins cleanly without contradictory policy keys claiming 'shared'.
    origins = {}
    wanted, _ = _resolve(drive, chunk_controls={'s'}, directions=directions, origins=origins)
    _assert_no_opposing(wanted, directions)
    assert set(wanted) == {'q', 's'} and origins == {'q': 'keys', 's': 'chunk'}

    # Contradictory chunk ({'z', 's'}) cancels z/s symmetrically while keeping perpendicular 'q'.
    drive_valid = Drive.model_validate(dict(view='pan', keys=['z', 'q']), context=dict(directions=directions))
    origins = {}
    wanted, _ = _resolve(drive_valid, chunk_controls={'z', 's', 'space'}, is_reflex_chunk=True,
                         directions=directions, origins=origins)
    _assert_no_opposing(wanted, directions)
    assert set(wanted) == {'q', 'space'} and origins == {'q': 'keys', 'space': 'chunk'}

    # Empty Directions() introduces no false conflicts.
    origins = {}
    wanted, _ = _resolve(Drive(view='pan', keys=['w']), chunk_controls={'s'}, directions=Directions(), origins=origins)
    assert wanted == ['w', 's'] and origins == {'w': 'keys', 's': 'chunk'}

    # Remapped direction mapped to a mouse button never emits opposing button alongside chunk direction.
    mouse_dirs = Directions(forward='mouse_left', backward='mouse_right')
    drive_btn = Drive.model_validate(dict(view='pan', keys=[], button='mouse_left'), context=dict(directions=mouse_dirs))
    origins = {}
    wanted, _ = _resolve(drive_btn, button='mouse_left', chunk_controls={'mouse_right'}, is_reflex_chunk=True,
                         directions=mouse_dirs, next_press=1.0, now=1.0, origins=origins)
    _assert_no_opposing(wanted, mouse_dirs)
    assert wanted == ['mouse_right'] and origins == {'mouse_right': 'chunk'}


def test_keys_expiration_and_reflex_release_lifecycle():
    drive = Drive(view='pan', keys=['w', 'shift'], keys_ms=300)
    wanted_1, _ = _resolve(drive, chunk_controls={'s', 'space'}, is_reflex_chunk=True, keys_expired=False)
    assert set(wanted_1) == {'shift', 's', 'space'} and 'w' not in wanted_1
    wanted_2, _ = _resolve(drive, chunk_controls=set(), is_reflex_chunk=False, keys_expired=False)
    assert wanted_2 == ['w', 'shift']
    wanted_3, _ = _resolve(drive, chunk_controls={'s'}, is_reflex_chunk=True, keys_expired=True)
    assert wanted_3 == ['s']
    wanted_4, _ = _resolve(drive, chunk_controls=set(), is_reflex_chunk=False, keys_expired=True)
    assert wanted_4 == []


def test_scheduler_confirmed_loss_reflex_releases_forward_before_backward_with_receipt_and_player_priority():
    region = Box(x=0, y=0, width=1280, height=720)
    controls = ['w', 'a', 's', 'd', 'shift', 'space']
    clock = [1.0]
    edges: list[tuple[str, bool, frozenset[str]]] = []
    held_phys: set[str] = set()
    recorded: list[tuple] = []

    def send_edge(key: str, down: bool) -> None:
        held_phys.add(key) if down else held_phys.discard(key)
        edges.append((key, down, frozenset(held_phys)))

    device = SimpleNamespace(
        verify_reflex=lambda *args: True,
        check=lambda: None,
        reflex_edge=send_edge,
        relinquish_reflex=lambda key: held_phys.discard(key),
    )
    player_held: set[str] = set()
    inputs = SimpleNamespace(
        dispatched=lambda *args: None,
        relinquish=lambda held: None,
        player=SimpleNamespace(shared_state=lambda: (0, frozenset(player_held))),
    )
    short = ShortHorizon(frozenset(), controls, lambda *args, **kw: recorded.append((args, kw)))
    short.directions = STANDARD
    scope = SimpleNamespace(max_ms=None, area=region, controls=controls)
    writer = DriveScheduler(device, inputs, 0.0, scope, clock=lambda: clock[0], short=short)

    def tick(t: float, generation: int = 1) -> None:
        clock[0] = t
        match = DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=generation, offset=None)
        signal = Signal(revision=1, seq=round(t * 1000), captured=t, arrived=t, since=1.0, streak=2,
                        match=match, controls=())
        writer.tick(signal, 1, Tuning(), lambda: False)

    on_loss = ActionChunk(
        steps=[
            ChunkAction(control='s', at_ms=0, duration_ms=120),
            ChunkAction(control='space', at_ms=0, duration_ms=120),
        ],
        preempt_movement=False,
    )
    short.publish(1, None, on_loss=on_loss, captured_ms=990)
    writer.pending = 1, Drive(view='pan', keys=['w', 'a', 'shift'], keys_ms=500)

    # 1. Policy activates: forward, left, shift pressed with 'keys' origin.
    tick(1.0)
    assert writer.down == {'w', 'a', 'shift'}

    # 2. Confirmed hit triggers reflex:confirmed_loss -> 'w' released BEFORE 's' pressed; 'a' and 'shift' stay held.
    short.confirm_loss(1050, 1, 1.05, writer.control_epoch, sample_ms=1050)
    tick(1.06)
    assert writer.down == {'a', 'shift', 's', 'space'}
    assert all(not {'w', 's'}.issubset(state) for _, _, state in edges)
    reflex_presses = {args[2]: args[7] for args, _ in recorded if args[3] is True and args[2] in ('s', 'space')}
    assert reflex_presses == {'s': 'reflex:confirmed_loss', 'space': 'reflex:confirmed_loss'}
    assert short.history[-1]['reason'] == 'confirmed_loss'
    assert short.history[-1]['presses'] == {'s': 1, 'space': 1}

    # 3. Reflex finishes at 1.18 -> 's'/'space' released BEFORE 'w' resumes.
    tick(1.20)
    assert writer.down == {'w', 'a', 'shift'}
    assert all(not {'w', 's'}.issubset(state) for _, _, state in edges)

    # 4. Player priority: player holds 'w' during a second backward reflex -> actor yields 's', transfers 'w'.
    player_held.add('w')
    event = dict(presses={})
    assert writer.chunks.trigger_reflex(on_loss, 'confirmed_loss', 1.25, cooldown_ms=0, event=event)
    tick(1.26)
    assert 's' not in writer.down and 'w' not in writer.down
    assert {'a', 'shift', 'space'} <= writer.down
    assert event['yielded'] == {'s': 'player_overlap'}
    assert writer.stats()['cooperation']['transferred'].get('w') == 1

    # 5. Keys expire at 1.50 and reflex ends -> all actor keys released cleanly.
    player_held.clear()
    tick(1.55)
    assert writer.down == set()
    assert all(not {'w', 's'}.issubset(state) for _, _, state in edges)
