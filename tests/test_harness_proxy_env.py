from __future__ import annotations

import os

from src.project_process_environment import apply_project_process_environment
from src.harness.adapters.antigravity import Adapter as AntigravityAdapter
from src.harness.contracts import HarnessContext


def test_antigravity_resident_inherits_parent_proxy_without_gateway(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "environ", os.environ.copy())
    os.environ["LC_ALL"] = "zh_CN.UTF-8"
    os.environ.pop("NO_PROXY", None)
    os.environ.pop("no_proxy", None)
    apply_project_process_environment({"network": {"httpProxy": "http://127.0.0.1:17891"}})
    monkeypatch.setattr("src.harness.adapters.resident.command_argv", lambda _: ["agy"])

    captured_envs = []

    class FakeAgy:
        def __init__(self, argv, **kwargs):
            captured_envs.append(dict(kwargs.get("env") or {}))
            self.frames = [
                {"event": "init", "conversation_id": "c1", "init": {"model": "gemini-4-neon-medium"}},
                {"event": "step_update", "step_update": {"conversation_id": "c1", "step_index": 1, "step_type": "agent_response", "state": "DONE", "text_delta": "ok"}},
                {"event": "result", "result": {"conversation_id": "c1", "status": "SUCCESS", "response": "ok"}},
            ]

        def set_cancel_source(self, source):
            pass

        def is_alive(self):
            return True

        def send(self, frame):
            pass

        def receive(self):
            return self.frames.pop(0)

        def close(self):
            pass

    monkeypatch.setattr("src.harness.adapters.antigravity.JsonlProcess", FakeAgy)
    adapter = AntigravityAdapter()
    ctx = HarnessContext(
        str(tmp_path / "config.json"),
        str(tmp_path),
        {"auth_mode": "native", "working_path": str(tmp_path)},
    )
    assert adapter.run("hi", ctx).text == "ok"
    adapter.close()
    assert captured_envs[0]["HTTPS_PROXY"] == "http://127.0.0.1:17891"
    assert captured_envs[0]["NO_PROXY"] == "localhost,127.0.0.1,::1"
    assert "AGY_LLM_GATEWAY_URL" not in captured_envs[0]
    assert captured_envs[0]["LANG"] == captured_envs[0]["LC_ALL"] == "en_US.UTF-8"
    assert captured_envs[0]["LANGUAGE"] == "en_US:en"
    assert os.environ["LC_ALL"] == captured_envs[0]["LC_ALL"]
