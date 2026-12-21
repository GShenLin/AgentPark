"""Skill entry points sharing the normal agent-owned ToolTask lifecycle."""
from pathlib import Path

from src.runtime_cancellation import cancel_source_from_agent, combine_cancel_sources
from src.desktop_annotations.contracts import AnnotationDrawing
from src.runtime_context.agent_environment_context import resolve_agent_working_directory
from src.runtime_context.agent_runtime_context import get_agent_runtime_context
from src.tool_contracts import current_tool_task, tool_json_payload
from .contracts import ComputerUseError, integer
from .fast_actor.runtime import steer_active_run, update_advisor_references
from .runtime import get_service, owner_for_agent
from .watch import WatchOptions, WindowWatch


def _owner(agent):
    if agent is None or get_agent_runtime_context(agent).remote_enabled:
        raise ComputerUseError('Desktop sessions require an owning local Agent.')
    return owner_for_agent(agent)


def start_window_watch(window, fps=5, duration_sec=60, retention_sec=30, question='',
                       review_interval_sec=5, max_reviews=4, control_windows=None, agent=None):
    task = current_tool_task()
    if task is None or task.tool_name != 'start_window_watch':
        raise ComputerUseError('Observation must run as an agent-owned tool task.')
    owner = _owner(agent)
    if not isinstance(window, dict) or not isinstance(question, str) or len(question) > 500:
        raise ComputerUseError('Expected a window object and a question of at most 500 characters.')
    if control_windows is None:
        control_windows = []
    if (not isinstance(control_windows, list) or len(control_windows) > 7
            or not all(isinstance(item, dict) for item in control_windows)):
        raise ComputerUseError('control_windows must contain at most seven additional window identities.')
    options = WatchOptions(integer(fps, 'fps', 1, 15), integer(duration_sec, 'duration_sec', 5, 300),
                           integer(retention_sec, 'retention_sec', 1, 60), question.strip(),
                           integer(review_interval_sec, 'review_interval_sec', 2, 60),
                           integer(max_reviews, 'max_reviews', 1, 12), tuple(control_windows))
    watch = WindowWatch(task.task_id, window, options, cancel_source_from_agent(agent))
    return tool_json_payload(watch.run(get_service(), owner))


def read_window_watch(task_id, seconds=5, end_seq=0, limit=0, keyframes=False, export=False,
                      wait_for='none', after=0, wait_seconds=10, agent=None):
    owner = _owner(agent)
    if not isinstance(task_id, str) or not task_id:
        raise ComputerUseError('Expected a non-empty task_id.')
    watch = get_service().watch_for(owner, task_id)
    if watch is None:
        raise ComputerUseError('No matching active watch. Use read_tool_task for its terminal status.')
    if not isinstance(export, bool) or not isinstance(keyframes, bool):
        raise ComputerUseError('export and keyframes must be booleans.')
    if wait_for not in ('none', 'frame', 'review', 'finding'):
        raise ComputerUseError('Invalid watch wait_for value.')
    if wait_for in ('review', 'finding') and not watch.question:
        raise ComputerUseError('Model review was not enabled for this watch.')
    return tool_json_payload(watch.read(
        seconds=integer(seconds, 'seconds', 1, 60), end_seq=integer(end_seq, 'end_seq', 0),
        limit=integer(limit, 'limit', 0, 4), keyframes=keyframes, wait_for=wait_for,
        after=integer(after, 'after', 0), wait_seconds=integer(wait_seconds, 'wait_seconds', 0, 30),
        directory=Path(resolve_agent_working_directory(agent)) if export else None,
        upstream=cancel_source_from_agent(agent),
    ))


def annotate_window_watch(task_id, seq, shapes, duration_seconds=4, agent=None):
    owner = _owner(agent)
    service = get_service()
    if not isinstance(task_id, str) or not task_id:
        raise ComputerUseError('Expected a non-empty task_id.')
    watch = service.watch_for(owner, task_id)
    if watch is None or watch.hud is None:
        raise ComputerUseError('No matching active observation HUD.')
    integer(seq, 'seq', 1)
    drawing = AnnotationDrawing(action='replace' if shapes else 'clear', shapes=shapes,
                                frame_id=str(seq), duration_seconds=integer(duration_seconds, 'duration_seconds', 1, 10))
    cancel = combine_cancel_sources(watch.cancel, cancel_source_from_agent(agent))
    bounds = None
    if shapes:
        with watch.condition:
            sample = watch.timeline.interval(1, seq)[-1]
        bounds = service.annotation_target(owner, watch, sample.bounds, cancel)
    watch.hud.annotate(drawing, bounds, cancel)
    return tool_json_payload({'status': 'success', 'action': drawing.action, 'seq': seq})


def steer_desktop_task(task_id, instruction=None, agent=None, *, reference_notes=None):
    owner = _owner(agent)
    if reference_notes is not None:
        if (not isinstance(task_id, str) or not task_id or instruction is not None
                or not isinstance(reference_notes, str)):
            raise ComputerUseError('Provide a task_id and either reference_notes or instruction.')
        revision = update_advisor_references(owner, task_id, reference_notes)
        return tool_json_payload({'status': 'success', 'reference_revision': revision})
    if not isinstance(task_id, str) or not task_id or not isinstance(instruction, str) or not 1 <= len(instruction.strip()) <= 500:
        raise ComputerUseError('Expected a task_id and a 1–500 character user instruction.')
    session = get_service().realtime_for(owner, task_id)
    if session is not None:
        return tool_json_payload({'status': 'success', 'instruction_applied': False,
                                  'next': 'Paused. Translate instruction to validated changes or stop.',
                                  **session.pause('steering')})
    watch = get_service().watch_for(owner, task_id)
    if watch is not None:
        return tool_json_payload({'status': 'success', **watch.steer(instruction.strip())})
    if not steer_active_run(owner, instruction, task_id=task_id):
        raise ComputerUseError('No matching active desktop task.')
    return tool_json_payload({'status': 'success', 'queued': True})


start_window_watch.tool_timeout_seconds = 20
read_window_watch.tool_timeout_seconds = 35
steer_desktop_task.tool_timeout_seconds = 5
annotate_window_watch.tool_timeout_seconds = 6
for _tool in (start_window_watch, read_window_watch, steer_desktop_task, annotate_window_watch):
    _tool.tool_cooperative_cancellation = True
