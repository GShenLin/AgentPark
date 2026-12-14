"""Immediate skill delivery must retain the running task's access boundary."""
from src.message_protocol import build_text_envelope
from src.node_storage.node_mid_turn_inputs import consume_mid_turn_user_inputs
from src.node_storage.runtime_state_memory_store import runtime_state_memory_store
from tests.test_node_message_queue import queue_app, managed_skills, submit, read, change


def test_selected_skill_cannot_be_injected_into_restricted_task(queue_app, managed_skills):
    client, _, path = queue_app
    runtime_state_memory_store.update(path, lambda state: state["inflight"].update(_access_role="nondeveloper"))
    message = build_text_envelope("Use this skill", role="user")
    message["parts"].append({"type": "meta", "meta": {"requested_skills": ["group/review"]}})
    item = submit(client, message)
    assert change(client, item, "send_now").status_code == 409
    assert read(client)["items"][0]["delivery"] == "queue"
    assert consume_mid_turn_user_inputs(path) == []
