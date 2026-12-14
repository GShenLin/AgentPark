"""A resident host and every newly launched bridge must share one generation."""
import importlib.util
from pathlib import Path
import shutil
from types import SimpleNamespace

import pytest

from src.harness.adapters import hermes_bridge, hermes_agent
from src.harness.adapters.hermes_protocol import PROTOCOL_VERSION


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_running_host_keeps_bridge_sources_after_checkout_changes(tmp_path):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    source = Path(hermes_bridge.__file__).parent
    names = ["hermes_bridge.py", "hermes_runner.py", "hermes_input.py", "hermes_completion.py", "hermes_protocol.py"]
    for name in names:
        shutil.copyfile(source / name, checkout / name)
    old_host = load(checkout / "hermes_bridge.py", "old_host_bridge")
    original = (checkout / "hermes_runner.py").read_text(encoding="utf-8")
    (checkout / "hermes_runner.py").write_text(original + "\n# newer checkout generation\n", encoding="utf-8")
    (checkout / "hermes_input.py").write_text("raise AssertionError('new input implementation')\n", encoding="utf-8")
    state = tmp_path / "node"
    old_runner = old_host.launch_path(state)
    assert old_runner.read_text(encoding="utf-8") == original
    assert "new input implementation" not in old_runner.with_name("hermes_input.py").read_text(encoding="utf-8")
    # Starting another child later still uses the importing host's generation.
    assert old_host.launch_path(tmp_path / "another-node").parent.name == old_runner.parent.name
    new_host = load(checkout / "hermes_bridge.py", "new_host_bridge")
    new_runner = new_host.launch_path(state)
    assert new_runner.parent != old_runner.parent
    assert old_runner.read_text(encoding="utf-8") == original
    assert "newer checkout generation" in new_runner.read_text(encoding="utf-8")


def test_modified_materialized_bundle_is_not_silently_reused(tmp_path):
    runner = hermes_bridge.launch_path(tmp_path)
    runner.write_text("modified", encoding="utf-8")
    with pytest.raises(RuntimeError, match="bridge generation was modified"):
        hermes_bridge.launch_path(tmp_path)


@pytest.mark.parametrize("version", [None, True, 0, PROTOCOL_VERSION + 1])
def test_host_rejects_incompatible_runner_before_sending_a_turn(tmp_path, monkeypatch, version):
    frames = []
    class Client:
        def __init__(self, *args, **kwargs):
            pass
        def send(self, frame):
            frames.append(frame)
        def receive(self):
            return {"type": "ready", "protocol_version": version}
    monkeypatch.setattr(hermes_agent, "JsonlProcess", Client)
    adapter = hermes_agent.Adapter()
    adapter.lease = SimpleNamespace(base_url="http://127.0.0.1/local-test")
    request = SimpleNamespace(state_dir=tmp_path, binding=SimpleNamespace(model_id="test"), cwd=str(tmp_path),
        instruction="", reasoning_effort="", cancel_source=None)
    with pytest.raises(RuntimeError, match="protocol mismatch"):
        adapter.open(request, ["python"], {}, None, None)
    assert [frame["type"] for frame in frames] == ["initialize"]
    assert frames[0]["protocol_version"] == PROTOCOL_VERSION
