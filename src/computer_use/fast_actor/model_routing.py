"""Resolve each Computer Use role once per task. Never mix credentials between providers."""
from __future__ import annotations

from dataclasses import dataclass, replace

from src.computer_use_settings import ComputerUseSettings, Role
from src.config_loader import ConfigLoader
from ..contracts import ComputerUseError
from .contracts import FastActorConfig, DEFAULT_FAST_PROVIDER, DEFAULT_FAST_MODEL
from .learning.contracts import LearningOptions


@dataclass(frozen=True)
class Endpoint:
    provider: str
    model: str
    effort: str
    config: dict | None = None

    def describe(self):
        return dict(provider_id=self.provider, model=self.model, reasoning_effort=self.effort)

    def provider_config(self):
        data = self.config if self.config is not None else ConfigLoader().get_provider_config(self.provider)
        return dict(data, model=self.model, reasoningEffort=self.effort)

    def client(self, factory, base):
        cfg = replace(base, provider_id=self.provider, model=self.model, reasoning_effort=self.effort)
        if self.config is None:
            return factory(cfg)
        return factory(cfg, provider_config=self.provider_config())


def owner_endpoint(agent):
    provider = getattr(agent, 'provider_name', None)
    config = getattr(agent, 'config', None)
    if provider and isinstance(config, dict) and config.get('model'):
        invocation = getattr(agent, '_agent_invocation', None)
        effort = None
        if invocation is not None and invocation.provider_id == provider:
            effort = invocation.send_kwargs.get(invocation.mapping.send['reasoning_effort'])
        return Endpoint(provider, config['model'], effort or config.get('reasoningEffort') or '', dict(config))
    return None


def custom(role: Role) -> Endpoint:
    config = ConfigLoader().get_provider_config(role.provider_id)
    if not isinstance(config, dict):
        raise ComputerUseError(f'Unavailable Computer Use provider: {role.provider_id}')
    return Endpoint(role.provider_id, role.model, role.reasoning_effort or 'low', dict(config))


def actor_endpoint(role, agent, provider, model, automatic):
    if provider or model:
        return Endpoint(provider or DEFAULT_FAST_PROVIDER, model or DEFAULT_FAST_MODEL, role.reasoning_effort or 'low')
    if role.source == 'custom':
        return custom(role)
    if role.source == 'agent':
        owner = owner_endpoint(agent)
        if owner is None:
            raise ComputerUseError('Computer Use Actor requires an agent model.')
        return replace(owner, effort=role.reasoning_effort or owner.effort)
    return Endpoint(*automatic(), role.reasoning_effort or 'low')


def auxiliary(role, agent, actor, *, learning=False):
    if role.source == 'custom':
        return custom(role)
    if role.source == 'actor' or (role.source == 'auto' and learning):
        selected = actor
    else:
        selected = owner_endpoint(agent)
    if selected is None:
        if role.source == 'auto':
            return None
        raise ComputerUseError('Computer Use role explicitly requires an agent model.')
    return replace(selected, effort=role.reasoning_effort or selected.effort)


def goal_verifier_role(roles: dict[str, Endpoint]) -> tuple[str, Endpoint]:
    """Resolve the post-release goal verifier from the explicitly configured verifier role (or review if absent)."""
    verifier = roles.get('verifier')
    if verifier is not None:
        return 'verifier', verifier
    review = roles.get('review')
    if review is not None:
        return 'review', review
    raise ComputerUseError('Goal verification requires a configured verifier or review role.')


def learning_options(settings: ComputerUseSettings, requested, *, live):
    if requested is None:
        if not live or not settings.auto_learn:
            return None
        requested = {}
    if not isinstance(requested, dict):
        raise ComputerUseError('learning must be an object.')
    defaults = settings.model_dump(include={'rounds', 'round_sec'})
    return LearningOptions.model_validate({**defaults, **requested})
