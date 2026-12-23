"""Trusted launch profiles; protocol controls belong to the agent, not this registry."""
from dataclasses import dataclass, replace
from typing import Callable

from .antigravity_environment import configure_native_environment
from .codex_executable import find_executable
from .install_manager import resolve_command
from .registry import AGENTPARK_ACP, RUNTIMES


def _codex_env(env: dict[str, str]) -> None:
    # CODEX_PATH is the adapter's explicit override. Otherwise share the
    # dedicated node's default CLI, including the native Windows npm binary.
    if env.get('CODEX_PATH'):
        return
    executable = find_executable(resolve_command('codex'))
    if executable is None:
        # A standalone adapter installation ships its own Codex dependency.
        return
    executable.configure_environment(env)
    env['CODEX_PATH'] = executable.path


def _antigravity_env(env):
    configure_native_environment(env)
    for key in ('GEMINI_API_KEY', 'GOOGLE_API_KEY', 'OPENAI_API_KEY', 'GOOGLE_APPLICATION_CREDENTIALS',
                'GOOGLE_CLOUD_PROJECT', 'GOOGLE_GENAI_USE_VERTEXAI'):
        env.pop(key, None)


@dataclass(frozen=True)
class Target:
    installation: str
    label: str
    args: tuple[str, ...]
    configure_env: Callable[[dict], None] = lambda env: None
    yolo_args: tuple[str, ...] = ()
    multiplex_sessions: bool = False

    def launch_args(self, approval_mode: str, *, graph_id: str = "default", discovery: bool = False) -> tuple[str, ...]:
        args = self.args
        if self.installation == AGENTPARK_ACP.id:
            args += ("--discovery",) if discovery else ("--graph", graph_id)
        if approval_mode == 'interactive':
            return args
        if approval_mode == 'yolo':
            return args + self.yolo_args
        raise ValueError(f'Unsupported approval mode for {self.label}: {approval_mode!r}')


TARGETS = {spec.id: Target(spec.id, spec.name, spec.acp_args)
           for spec in RUNTIMES if spec.acp_args is not None}
TARGETS['codex_acp'] = replace(TARGETS['codex_acp'], configure_env=_codex_env)
TARGETS['antigravity'] = replace(TARGETS['antigravity'], configure_env=_antigravity_env,
                                  yolo_args=('--dangerously-skip-permissions',),
                                  multiplex_sessions=True)
TARGETS[AGENTPARK_ACP.id] = replace(TARGETS[AGENTPARK_ACP.id], multiplex_sessions=True)
DEFAULT_CONFIG = {'target': '', 'selections': {}}


def parse_config(value):
    if not isinstance(value, dict) or set(value) != {'target', 'selections'}:
        raise ValueError('ACP configuration requires target and selections.')
    target, selections = value['target'], value['selections']
    if target == '':
        raise ValueError('Select an installed ACP target before running this node.')
    if not isinstance(target, str) or target not in TARGETS:
        raise ValueError(f'Unknown ACP target: {target!r}')
    if not isinstance(selections, dict) or not all(
        isinstance(k, str) and k and (isinstance(v, bool) or (isinstance(v, str) and v))
        for k, v in selections.items()
    ):
        raise ValueError('ACP selections must map option IDs to nonempty string or boolean values.')
    return target, dict(selections)
