"""Rejected model proposals cannot silently replace a validated, ongoing action."""
from types import SimpleNamespace

from src.computer_use.fast_actor.live import Decision
from tests.test_computer_use_actor_plans import game, run_actor
from tests.test_computer_use_live import live


def test_schema_error_keeps_the_writer_on_its_original_policy(game):
    service, device = game
    prompts = []

    def decide(**kw):
        prompts.append(kw['prompt_text'])
        if len(prompts) == 1:
            return Decision(kind='drive', summary='moving', drive=dict(view='pan', keys=['w']))
        assert device.events == [('w', True)]
        if len(prompts) == 2:
            return Decision(kind='drive', summary='invalid', drive=dict(view='pan', keys=['w', 's']))
        assert 'Previous schema error' in prompts[-1]
        return Decision(kind='done', summary='verified')

    result = run_actor(service, SimpleNamespace(decide_live=decide), gameplay=live(service))
    assert result.status == 'completed' and len(prompts) == 3
    assert result.turn_timings[0].reflex['policies'] == 1
    assert device.events == [('w', True), ('w', False)]
