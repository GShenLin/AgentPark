"""Positive and negative tests for last-frame evidence cutoffs and actor/player trigger separation."""
from dataclasses import replace
import json
from threading import Event
from time import perf_counter
from types import SimpleNamespace as NS

from src.computer_use.fast_actor.learning.archive import Archive
from src.computer_use.fast_actor.learning.recording import Clip, Edge, Episode, PlayerTimeline
from src.computer_use.fast_actor.learning.strategy import Strategy
from src.computer_use.fast_actor.learning.teaching import Curriculum, TeachingReview
from src.computer_use.fast_actor.learning.teaching_evidence import assess_input, build_teaching_timeline, verifiable_inputs
from src.computer_use.fast_actor.learning.tutor import Tutor
from src.computer_use.realtime.learned_state import StateMonitor
from src.player_teaching import TeachingInbox
from tests.test_computer_use_teaching_isolation import _finding, _player_demo, _sample, _scene


def _real_episode(
    edges,
    *,
    last_ms: int = 5000,
    step_ms: int = 100,
    controls=('f',),
    player_trace=None,
):
    ep = Episode((160, 120), None, (), frozenset(), set(controls))
    ep.player_trace = player_trace
    for idx, ms in enumerate(range(0, last_ms + 1, step_ms)):
        ep.frames.append(_sample(idx, ms, active=(idx < 5)))
    ep.edges.extend(edges)
    return ep


def _roundtrip(tmp_path, name: str, book: Curriculum) -> Curriculum:
    archive = Archive(tmp_path, name)
    st = Strategy()
    st.curriculum = book
    archive.save(st)
    restored = Strategy()
    archive.restore(restored)
    return restored.curriculum


def _seeded_book(tmp_path, *, intent='prefer', control='f', pre_verified=False):
    book = Curriculum()
    shown = set(range(10))
    controls = {control}
    book.apply(
        _finding(control=control, intent=intent),
        replace(_scene(), player_actions=_player_demo(control=control)),
        shown,
        set(),
        controls,
        'seed_demo',
    )
    if pre_verified:
        rep_clip = replace(_scene(), inputs=(Edge(250, 1, control, True, 0, 0), Edge(345, 1, control, False, 0, 0)))
        row, = book.apply(_finding(prior=1, source='actor', control=control, intent=intent), rep_clip, shown, set(), controls, 'seed_rep')
        assert row['status'] == 'verified'
    return _roundtrip(tmp_path, f'seed_{intent}_{pre_verified}', book)


def _run_tutor(ep, book, *, reply_fn, preplay=(), inspect_brief=False):
    prompts = []

    class _Client:
        def structured_review(self, *args, prompt_text, **kw):
            payload = json.loads(prompt_text)
            prompts.append(payload)
            return reply_fn(payload)

        def close(self):
            pass

    inbox = TeachingInbox()
    tutor = Tutor(inbox, _Client, Event(), 'goal', book, preplay=preplay, inspect_brief=inspect_brief)
    try:
        tutor.tick(ep, perf_counter())
        tutor.finish(ep)
    finally:
        inbox.close()
    return tutor, prompts


def _monitor_state(book, ep):
    monitor = StateMonitor()
    monitor.install(book.rules)
    blocked = frozenset()
    for idx in (1, 2):
        blocked = monitor.observe(ep.frames[idx].decode(), idx, 1)
    return dict(monitor.entries), sorted(blocked)


def _reply_for_press(press_ms: int = 250, *, intent='prefer', feedback='support'):
    def _build(payload):
        frames = payload['displayed_frames']
        before = max(fid for fid, ms, _ in frames if ms <= press_ms)
        after = max(fid for fid, ms, _ in frames if ms > press_ms)
        return _finding(prior=1, source='actor', before=before, after=after, intent=intent, visual=None, feedback=feedback)
    return _build


def _all_input_times_le(inputs_list, limit_ms: int) -> bool:
    return all(
        (item['down'] is None or item['down'] <= limit_ms)
        and (item['up'] is None or item['up'] <= limit_ms)
        for item in inputs_list
    )


def test_real_episode_last_frame_boundary_prefer_avoid_contradict_and_roundtrip(tmp_path):
    rep = _reply_for_press(250)

    # 1. Exact release at last_ms=5000 is in-clip and verifies cleanly through Archive roundtrip.
    book = _seeded_book(tmp_path)
    ep_exact = _real_episode([Edge(250, 1, 'f', True, 0, 0), Edge(5000, 1, 'f', False, 0, 0)], last_ms=5000)
    tutor, prompts = _run_tutor(ep_exact, book, reply_fn=rep)
    assert len(prompts) == 1 and tutor.through == 50 and tutor.events[0]['testing'] is True
    assert tutor.curriculum.rules[0].verified
    assert tutor.curriculum.rules[0].evidence[-1].actual_release_ms == 5000
    reloaded = _roundtrip(tmp_path, 'exact_5000', tutor.curriculum)
    entries, unavailable = _monitor_state(reloaded, ep_exact)
    assert reloaded.rules[0].verified and entries == {1: 'f'} and unavailable == []

    # 2. Release 1ms past last_ms (5001 > 5000) must NOT fire testing, advance through, or verify prefer/avoid.
    for intent in ('prefer', 'avoid'):
        book_a = _seeded_book(tmp_path, intent=intent)
        ep_after = _real_episode([Edge(250, 1, 'f', True, 0, 0), Edge(5001, 1, 'f', False, 0, 0)], last_ms=5000)
        tutor_a, prompts_a = _run_tutor(ep_after, book_a, reply_fn=_reply_for_press(250, intent=intent))
        assert prompts_a == [] and tutor_a.through == -1 and not tutor_a.events
        assert not tutor_a.curriculum.rules[0].verified
        entries_a, unavail_a = _monitor_state(_roundtrip(tmp_path, f'after_{intent}', tutor_a.curriculum), ep_after)
        assert entries_a == {} and unavail_a == []

    # 3. Release 1ms past last_ms cannot trigger contradiction to revoke an already-verified rule.
    book_c = _seeded_book(tmp_path, pre_verified=True)
    ep_contra = _real_episode([Edge(250, 1, 'f', True, 0, 0), Edge(5001, 1, 'f', False, 0, 0)], last_ms=5000)
    tutor_c, prompts_c = _run_tutor(ep_contra, book_c, reply_fn=_reply_for_press(250, feedback='contradict'))
    assert prompts_c == [] and tutor_c.through == -1 and tutor_c.curriculum.rules[0].verified
    assert _monitor_state(_roundtrip(tmp_path, 'contra_after', tutor_c.curriculum), ep_contra)[0] == {1: 'f'}

    # 4. Once a later real frame covers 5001 (last_ms=5100), the same release becomes valid and verifies.
    book_l = _seeded_book(tmp_path)
    ep_later = _real_episode([Edge(250, 1, 'f', True, 0, 0), Edge(5001, 1, 'f', False, 0, 0)], last_ms=5100)
    tutor_l, prompts_l = _run_tutor(ep_later, book_l, reply_fn=rep)
    assert len(prompts_l) == 1 and tutor_l.through == 51 and tutor_l.curriculum.rules[0].verified
    assert tutor_l.curriculum.rules[0].evidence[-1].actual_release_ms == 5001
    assert _monitor_state(_roundtrip(tmp_path, 'later_5100', tutor_l.curriculum), ep_later)[0] == {1: 'f'}


def test_forced_explicit_teaching_cannot_bypass_last_frame_boundary(tmp_path):
    book = _seeded_book(tmp_path)
    ep = _real_episode([Edge(250, 1, 'f', True, 0, 0), Edge(5001, 1, 'f', False, 0, 0)], last_ms=5000)
    tutor, prompts = _run_tutor(
        ep,
        book,
        reply_fn=_reply_for_press(250),
        preplay=['Check f in this window'],
        inspect_brief=True,
    )
    assert len(prompts) == 1
    assert tutor.events[0]['testing'] is False
    assert prompts[0]['verifiable_inputs'] == []
    assert _all_input_times_le(prompts[0]['inputs'], 5000)
    change = tutor.events[0]['changes'][0]
    assert change['status'] == 'rejected' and change['reason'] == 'missing_up'
    assert not tutor.curriculum.rules[0].verified
    reloaded = _roundtrip(tmp_path, 'forced_after', tutor.curriculum)
    assert len(reloaded.rules[0].evidence) == 1
    assert _monitor_state(reloaded, ep)[0] == {}


def test_release_after_cited_after_frame_but_within_clip_remains_valid_and_direct_unbounded_clip_bounded(tmp_path):
    # Release at 700ms is after cited after=300ms (shown frame 3), yet still inside clip ending at 5000ms -> valid.
    book = _seeded_book(tmp_path)
    ep = _real_episode([Edge(250, 1, 'f', True, 0, 0), Edge(700, 1, 'f', False, 0, 0)], last_ms=5000)

    def _reply_early_after(payload):
        frames = payload['displayed_frames']
        before = max(fid for fid, ms, _ in frames if ms <= 250)
        after = min(fid for fid, ms, _ in frames if 250 < ms < 700)
        return _finding(prior=1, source='actor', before=before, after=after, visual=None, feedback='support')

    tutor, prompts = _run_tutor(ep, book, reply_fn=_reply_early_after)
    assert len(prompts) == 1 and tutor.curriculum.rules[0].verified
    obs = tutor.curriculum.rules[0].evidence[-1]
    assert obs.actual_press_ms == 250 and obs.actual_release_ms == 700 and obs.input_verified is True

    # Direct synthetic Clip containing an out-of-bounds release (> clip.samples[-1].ms) is bounded everywhere.
    raw_clip = replace(
        _scene(),
        inputs=(Edge(250, 1, 'f', True, 0, 0), Edge(950, 1, 'f', False, 0, 0)),
        player_actions=dict(from_ms=0, through_ms=900, actions=[], incomplete=False),
    )
    verdict = assess_input(raw_clip, 'actor', 'f', 200, 600)
    assert not verdict.concludable and 'missing_up' in verdict.issues
    assert verifiable_inputs(raw_clip, set(range(10)), {'f'}) == []
    _, payload, _ = build_teaching_timeline(raw_clip, controls={'f'}, tracked_controls={'f'})
    assert payload['verifiable_inputs'] == []
    assert _all_input_times_le(payload['inputs'], 900)

    # Direct synthetic player action releasing after clip.samples[-1].ms is also bounded as missing_up.
    raw_player_clip = replace(
        _scene(),
        player_actions=dict(
            from_ms=0, through_ms=900, incomplete=False,
            actions=[dict(control='f', at_ms=250, duration_ms=700, continued=False, held=False)],
        ),
    )
    p_verdict = assess_input(raw_player_clip, 'player', 'f', 200, 600)
    assert not p_verdict.concludable and 'missing_up' in p_verdict.issues


def test_r171_real_episode_late_release_blocked_at_f793_and_allowed_at_f796(tmp_path):
    book = Curriculum()
    book.apply(
        _finding(source='statement', teaching=1, visual=None, feedback='unclear', control='w', intent='observe'),
        _scene(), set(range(10)), {1}, {'w'}, 'seed_w',
    )
    base_frames = tuple(_sample(fid, 9800 + (fid - 525) * 17) for fid in range(525, 794, 4))
    frames_793 = (*base_frames[:-1], _sample(793, 14560))

    # At F793@14560ms with late release w@14602ms already written to episode.edges -> must NOT fire.
    ep_793 = Episode((64, 64), None, (), frozenset(), {'w'})
    ep_793.frames.extend(frames_793)
    ep_793.edges.extend([Edge(13137, 1, 'w', True, 0, 0), Edge(14602, 1, 'w', False, 0, 0)])
    tutor_793, prompts_793 = _run_tutor(ep_793, book, reply_fn=lambda p: TeachingReview(findings=[]))
    assert prompts_793 == [] and tutor_793.through == -1 and not tutor_793.events

    # Once F796@14610ms arrives covering 14602ms -> fires testing and includes w@13137..14602.
    ep_796 = Episode((64, 64), None, (), frozenset(), {'w'})
    ep_796.frames.extend((*frames_793, _sample(796, 14610)))
    ep_796.edges.extend([Edge(13137, 1, 'w', True, 0, 0), Edge(14602, 1, 'w', False, 0, 0)])
    tutor_796, prompts_796 = _run_tutor(ep_796, book, reply_fn=lambda p: TeachingReview(findings=[]))
    assert len(prompts_796) == 1 and tutor_796.through == 796 and tutor_796.events[0]['testing'] is True
    assert any(v['control'] == 'w' and v['press_ms'] == 13137 and v['release_ms'] == 14602
               for v in prompts_796[0]['verifiable_inputs'])


def test_actor_testing_separated_from_player_demo_across_confounded_and_clean_cases(tmp_path):
    book = _seeded_book(tmp_path)

    def _trace(at_ms: int, duration_ms: int = 15):
        tl = PlayerTimeline({'f'})
        tl.sample(
            dict(
                available=True,
                events=[
                    dict(source='player', control='f', at_ms=at_ms, down=True),
                    dict(source='player', control='f', at_ms=at_ms + duration_ms, down=False),
                ],
            ),
            5000,
        )
        return tl

    confounded_actor = [
        Edge(250, 1, 'f', True, 0, 0),
        Edge(290, 1, 'move_relative', True, 90, 0),
        Edge(345, 1, 'f', False, 0, 0),
    ]
    clean_actor = [Edge(250, 1, 'f', True, 0, 0), Edge(345, 1, 'f', False, 0, 0)]

    # 1. Player alone at 4600ms (400ms < 450ms demo threshold) -> must not fire.
    ep_p400 = _real_episode([], last_ms=5000, player_trace=_trace(4600))
    t1, p1 = _run_tutor(ep_p400, book, reply_fn=lambda p: TeachingReview(findings=[]))
    assert p1 == [] and t1.through == -1

    # 2. Confounded Actor + immature Player@4600ms -> testing must stay False, must not fire.
    ep_mix400 = _real_episode(confounded_actor, last_ms=5000, player_trace=_trace(4600))
    t2, p2 = _run_tutor(ep_mix400, book, reply_fn=lambda p: TeachingReview(findings=[]))
    assert p2 == [] and t2.through == -1

    # 3. Confounded Actor + immature Player@4651ms (349ms) -> must not fire.
    ep_mix349 = _real_episode(confounded_actor, last_ms=5000, player_trace=_trace(4651))
    t3, p3 = _run_tutor(ep_mix349, book, reply_fn=lambda p: TeachingReview(findings=[]))
    assert p3 == [] and t3.through == -1

    # 4. Confounded Actor + mature Player@4550ms (>=450ms) -> fires via demo with testing=False, only player verifiable.
    ep_mix450 = _real_episode(confounded_actor, last_ms=5000, player_trace=_trace(4550))
    t4, p4 = _run_tutor(ep_mix450, book, reply_fn=lambda p: TeachingReview(findings=[]))
    assert len(p4) == 1 and t4.through == 50 and t4.events[0]['testing'] is False
    assert [(v['source'], v['press_ms']) for v in p4[0]['verifiable_inputs']] == [('player', 4550)]

    # 5. Clean Actor@250..345 + Player@4600ms -> fires testing=True and exposes both clean inputs.
    ep_clean = _real_episode(clean_actor, last_ms=5000, player_trace=_trace(4600))
    t5, p5 = _run_tutor(ep_clean, book, reply_fn=lambda p: TeachingReview(findings=[]))
    assert len(p5) == 1 and t5.through == 50 and t5.events[0]['testing'] is True
    assert [(v['source'], v['press_ms']) for v in p5[0]['verifiable_inputs']] == [('actor', 250), ('player', 4600)]


def test_tutor_tick_calls_formal_episode_clip_with_through_frame_and_wait_shadow_false(tmp_path):
    book = _seeded_book(tmp_path)
    frames = tuple(_sample(i, i * 100) for i in range(51))
    edges = (Edge(250, 1, 'f', True, 0, 0), Edge(345, 1, 'f', False, 0, 0))
    clip_calls = []

    def fake_clip(*, through_frame=None, wait_shadow=True):
        clip_calls.append((through_frame, wait_shadow))
        return Clip(frames, edges, (), ())

    ep = NS(frames=frames, edges=edges, short=NS(controls={'f'}), monitor=StateMonitor(), player_trace=None, clip=fake_clip)
    tutor, prompts = _run_tutor(ep, book, reply_fn=lambda p: TeachingReview(findings=[]))
    assert clip_calls == [(50, False)]
    assert len(prompts) == 1 and tutor.through == 50 and tutor.events[0]['testing'] is True
