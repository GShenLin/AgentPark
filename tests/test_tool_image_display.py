from __future__ import annotations

import base64
from io import BytesIO
import json
import os
from types import SimpleNamespace

from PIL import Image

from src.node_storage.memory.writer import append_node_tool_call_entry, append_node_memory_entry
from src.node_storage.node_memory_conversation import read_conversation
from src.node_storage.node_tool_history import build_tool_image_history_envelope
from src.node_storage.runtime_event_store import normalize_runtime_event
from src.tool.base_tool import BaseTool
from src.tool.tool_call_protocol import from_openai_tool_call


def _png_base64(size=(32, 24), color="blue") -> str:
    buf = BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _jpg_base64(size=(40, 30), color="green") -> str:
    buf = BytesIO()
    Image.new("RGB", size, color).save(buf, format="JPEG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _make_agent_with_memory(tmp_path):
    memory_dir = tmp_path / "memories" / "default" / "Agent1"
    memory_dir.mkdir(parents=True, exist_ok=True)
    memory_path = str(memory_dir / "memory.md")
    messages_path = str(memory_dir / "messages.jsonl")
    events: list[dict] = []

    def on_event(event: dict):
        events.append(event)
        if event.get("type") == "tool_call_end":
            normalized = normalize_runtime_event(event)
            append_node_tool_call_entry(memory_path, messages_path, normalized)

    agent = SimpleNamespace(
        config={"working_path": str(tmp_path), "model": "vision-test", "responsesApi": True},
        current_memory_path=memory_path,
        tool_event_callback=on_event,
    )
    return agent, memory_path, messages_path, events


def test_view_image_persists_visible_conversation_image_and_preserves_model_input(tmp_path):
    agent, memory_path, messages_path, events = _make_agent_with_memory(tmp_path)
    append_node_memory_entry(memory_path, messages_path, "user", "看看这张图")

    img_path = tmp_path / "sample.png"
    Image.new("RGB", (64, 48), "red").save(img_path)

    tools = BaseTool(agent)
    tools.addTool("system_tools")
    call = from_openai_tool_call({
        "id": "call-view-1",
        "function": {"name": "view_image", "arguments": json.dumps({"path": img_path.name})},
    })
    execution = tools.execute_tool_call(call)

    assert execution.status == "completed"
    cleaned = json.loads(execution.cleaned_result)
    assert cleaned["image_path"] == str(img_path)
    assert len(execution.images) == 1
    assert execution.images[0]["path"] == str(img_path.resolve())

    end_event = next(e for e in events if e.get("type") == "tool_call_end")
    assert len(end_event["tool_images"]) == 1
    assert end_event["tool_images"][0]["resource"]["uri"] == str(img_path.resolve())
    assert end_event["tool_images"][0]["resource"]["source"] == "tool_image"

    append_node_memory_entry(memory_path, messages_path, "assistant", "已查看图片。")
    conversation = read_conversation(memory_path, messages_path, running=False)
    image_messages = [m for m in conversation if m["id"] == "tool-image-call-view-1"]
    assert len(image_messages) == 1
    assert image_messages[0]["role"] == "assistant_progress"
    assert image_messages[0]["parts"][0] == {
        "type": "meta",
        "meta": {
            "kind": "tool_image",
            "context_policy": "exclude",
            "tool_name": "view_image",
            "call_id": "call-view-1",
            "caption": "view_image · sample.png (64x48)",
        },
    }
    assert image_messages[0]["parts"][1]["type"] == "resource"
    assert image_messages[0]["parts"][1]["resource"]["uri"] == str(img_path.resolve())


def test_computer_use_state_and_roi_save_files_inject_paths_and_deduplicate(tmp_path):
    agent, memory_path, messages_path, events = _make_agent_with_memory(tmp_path)
    append_node_memory_entry(memory_path, messages_path, "user", "截个屏看看")

    shot_b64 = _jpg_base64((128, 72), "green")
    roi_b64 = _png_base64((40, 40), "yellow")
    state_payload = {
        "status": "success",
        "kind": "computer_use_state",
        "observation_id": "obs-123",
        "window": {"id": 100, "title": "MF [调试游戏]"},
        "screenshots": [{
            "id": "shot-abc",
            "screenshotId": "shot-abc",
            "image_order": 0,
            "window": {"id": 100, "title": "MF [调试游戏]"},
            "width": 128,
            "height": 72,
            "mime_type": "image/jpeg",
            "base64_image": shot_b64,
        }],
    }
    roi_payload = {
        "status": "success",
        "kind": "computer_use_roi",
        "observation_id": "obs-123",
        "window": {"id": 100, "title": "MF [调试游戏]"},
        "roi": {
            "origin_x": 10,
            "origin_y": 20,
            "width": 40,
            "height": 40,
            "mime_type": "image/png",
            "base64_image": roi_b64,
        },
    }

    tools = BaseTool(agent)
    tools.register_external_tool(
        {"type": "function", "function": {"name": "get_window_state", "parameters": {"type": "object", "properties": {}}}},
        lambda: json.dumps(state_payload, ensure_ascii=False),
    )
    tools.register_external_tool(
        {"type": "function", "function": {"name": "inspect_region", "parameters": {"type": "object", "properties": {}}}},
        lambda: json.dumps(roi_payload, ensure_ascii=False),
    )
    tools.register_external_tool(
        {"type": "function", "function": {"name": "replay_same_shot", "parameters": {"type": "object", "properties": {}}}},
        lambda: json.dumps(state_payload, ensure_ascii=False),
    )

    state_exec = tools.execute_tool_call(from_openai_tool_call({
        "id": "call-state-1",
        "function": {"name": "get_window_state", "arguments": "{}"},
    }))
    state_json = json.loads(state_exec.cleaned_result)
    saved_shot = state_json["image_path"]
    assert saved_shot and os.path.isfile(saved_shot)
    assert saved_shot.endswith(".jpg")
    assert state_json["screenshots"][0]["image_path"] == saved_shot
    assert state_json["screenshots"][0]["base64_image"] == "<base64_image_data_truncated>"
    assert state_exec.images[0]["base64"] == shot_b64
    assert state_exec.images[0]["path"] == saved_shot

    roi_exec = tools.execute_tool_call(from_openai_tool_call({
        "id": "call-roi-1",
        "function": {"name": "inspect_region", "arguments": "{}"},
    }))
    roi_json = json.loads(roi_exec.cleaned_result)
    saved_roi = roi_json["image_path"]
    assert saved_roi and os.path.isfile(saved_roi)
    assert saved_roi.endswith(".png")
    assert roi_json["roi"]["image_path"] == saved_roi

    # Replaying the exact same screenshot ID (e.g. wait_tool_task after start_desktop_task)
    # reuses the saved image_path without duplicating the conversation image card.
    replay_exec = tools.execute_tool_call(from_openai_tool_call({
        "id": "call-replay-1",
        "function": {"name": "replay_same_shot", "arguments": "{}"},
    }))
    assert json.loads(replay_exec.cleaned_result)["image_path"] == saved_shot
    replay_end = next(e for e in events if e.get("call_id") == "call-replay-1" and e.get("type") == "tool_call_end")
    assert "tool_images" not in replay_end

    append_node_memory_entry(memory_path, messages_path, "assistant", "已截图并放大查看。")
    conversation = read_conversation(memory_path, messages_path, running=False)
    image_ids = [m["id"] for m in conversation if m["id"].startswith("tool-image-")]
    assert image_ids == ["tool-image-call-state-1", "tool-image-call-roi-1"]


def test_remote_view_image_persists_base64_locally_when_remote_path_missing(tmp_path):
    agent, memory_path, messages_path, events = _make_agent_with_memory(tmp_path)
    remote_b64 = _png_base64((20, 20), "purple")
    tools = BaseTool(agent)
    tools.register_external_tool(
        {"type": "function", "function": {"name": "view_image", "parameters": {"type": "object", "properties": {}}}},
        lambda: json.dumps({
            "kind": "local_image",
            "status": "success",
            "image_path": "/remote/only/screen.png",
            "mime_type": "image/png",
            "detail": "high",
            "width": 20,
            "height": 20,
            "base64_image": remote_b64,
        }),
    )
    execution = tools.execute_tool_call(from_openai_tool_call({
        "id": "call-remote-view",
        "function": {"name": "view_image", "arguments": "{}"},
    }))
    assert execution.status == "completed"
    end_event = next(e for e in events if e.get("type") == "tool_call_end")
    saved_uri = end_event["tool_images"][0]["resource"]["uri"]
    assert os.path.isfile(saved_uri)
    assert base64.b64decode(remote_b64) == open(saved_uri, "rb").read()


def test_tool_image_history_envelope_returns_none_without_tool_images():
    assert build_tool_image_history_envelope({"call_id": "c1", "name": "read_file"}) is None
