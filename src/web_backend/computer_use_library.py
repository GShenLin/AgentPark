"""Owner-only project memory management."""
from fastapi import HTTPException


def mission_activity():
    from src.computer_use.fast_actor.learning.library import project_root
    from src.computer_use.fast_actor.mission_activity import read_activity
    return read_activity(project_root())


def read_library():
    from src.computer_use.fast_actor.learning.library import inventory
    return inventory()


def edit_library(payload: dict):
    from src.computer_use.fast_actor.learning.library import Mutation, change
    from src.computer_use.fast_actor.runtime import _active_runs, _registry_lock

    with _registry_lock:
        if _active_runs:
            raise HTTPException(409, 'A desktop task is running. Finish it before editing memory.')
        try:
            change(Mutation.model_validate(payload))
        except (ValueError, FileNotFoundError) as exc:
            raise HTTPException(400, str(exc)) from exc
    return read_library()
