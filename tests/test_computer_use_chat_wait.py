"""A released owner message can wake a report without cancelling a cooperative task."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest

from src.node_storage.node_mid_turn_inputs import consume_mid_turn_user_inputs
from src.player_teaching import TeachingInbox, notify_immediate_message
from src.runtime_context.agent_runtime_context import AgentRuntimeContext
from src.tool.tool_tasks import ToolTask
from tests.test_node_message_queue import change, queue_app, submit


@pytest.mark.parametrize("during_wait", [True, False])
def test_immediate_owner_message_wakes_only_current_wait_and_only_once(queue_app, during_wait):
    client, _, path = queue_app
    ready, release = Event(), Event()
    inbox = TeachingInbox()
    directory = Path(path).parent

    def session():
        inbox.bind(AgentRuntimeContext(graph_id="work", node_directory=str(directory)))
        ready.set()
        try:
            assert release.wait(10)
            return {"status": "success", "finished_review": True}
        finally:
            inbox.close()

    task = ToolTask(tool_name="example", agent=SimpleNamespace(), cancel_source=None, operation=session)
    task.worker.start()
    try:
        assert ready.wait(3)
        item = submit(client, "Consider the second observation")
        notify_immediate_message("work", directory/"other")
        assert "report_reason" not in task.wait(0).result
        with ThreadPoolExecutor(1) as pool:
            wait = pool.submit(task.wait, 3) if during_wait else None
            assert change(client, item, "send_now").status_code == 200
            report = wait.result(timeout=1) if wait else task.wait(0)
        assert report.result["report_reason"] == "immediate_message"
        assert report.status == "running" and not report.result["cancel_requested"]
        assert not task.cancel.is_set() and not task.done.is_set()
        assert "report_reason" not in task.wait(0).result
        assert len(consume_mid_turn_user_inputs(path)) == 1
        assert not consume_mid_turn_user_inputs(path)
        assert len(inbox.since(0)) == 1
    finally:
        release.set()
        task.worker.join(3)
    assert task.result.result["finished_review"] and not task.cancel.is_set()
