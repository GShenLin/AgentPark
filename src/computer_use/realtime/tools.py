"""Skill boundary for finite local reflex leases."""
from src.runtime_cancellation import cancel_source_from_agent
from src.tool_contracts import current_tool_task, tool_json_payload
from ..contracts import ComputerUseError, integer
from ..runtime import get_service
from ..watch_tools import _owner
from .policy import Policy, Tuning, inline_schema
from .session import RealtimeSession


def start_realtime_session(window, observation_id, policy, duration_sec=15, stop_if='', agent=None, *,
                           remember_cue=False, cue_id='', finish_on_cap=False):
    task = current_tool_task()
    if task is None or task.tool_name != 'start_realtime_session':
        raise ComputerUseError('Realtime control requires an agent-owned tool task.')
    owner = _owner(agent)
    if not isinstance(window, dict) or not isinstance(observation_id, str) or not observation_id:
        raise ComputerUseError('Expected window and observation_id.')
    if not isinstance(stop_if, str) or len(stop_if) > 500:
        raise ComputerUseError('Expected a stop condition of at most 500 characters.')
    if not isinstance(remember_cue, bool) or not isinstance(finish_on_cap, bool):
        raise ComputerUseError('Expected boolean remember_cue and finish_on_cap.')
    if not isinstance(cue_id, str) or (cue_id and (remember_cue or len(cue_id) != 32)):
        raise ComputerUseError('Supply a calibrated cue_id or remember_cue, never both.')
    run = RealtimeSession(task.task_id, Policy.model_validate(policy), integer(duration_sec, 'duration_sec', 2),
                          stop_if.strip(), cancel_source_from_agent(agent), remember_cue=remember_cue,
                          cue_id=cue_id, finish_on_cap=finish_on_cap)
    return tool_json_payload(run.run(get_service(), owner, dict(window=window, observation_id=observation_id)))


def _owned(task_id, agent):
    if not isinstance(task_id, str) or not task_id:
        raise ComputerUseError('Expected a task ID.')
    run = get_service().realtime_for(_owner(agent), task_id)
    if run is None:
        raise ComputerUseError('No matching active realtime session; check read_tool_task.')
    return run


def read_realtime_session(task_id, limit=0, agent=None):
    run = _owned(task_id, agent)
    return tool_json_payload(dict(status='success', **run.read(integer(limit, 'limit', 0, 4))))


def update_realtime_policy(task_id, expected_revision, changes, agent=None):
    run = _owned(task_id, agent)
    return tool_json_payload(dict(status='success', **run.update(integer(expected_revision, 'revision', 0), changes)))


def policy_schema():
    return inline_schema(Policy)


def changes_schema():
    value = Tuning.model_json_schema()
    for field in value['properties'].values():
        field.pop('default', None)
    return dict(value, minProperties=1)


start_realtime_session.tool_timeout_seconds = 20
read_realtime_session.tool_timeout_seconds = 5
update_realtime_policy.tool_timeout_seconds = 5
for _tool in (start_realtime_session, read_realtime_session, update_realtime_policy):
    _tool.tool_cooperative_cancellation = True
