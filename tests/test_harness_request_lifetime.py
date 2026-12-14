"""A native child can outlive a saved node deadline and remain cancellable."""
import json
import sys
import threading

from src.harness.adapters.pi import Adapter
from src.harness.contracts import HarnessContext


def test_resident_turn_outlives_saved_timeout_and_reuses_child(tmp_path, monkeypatch):
    monkeypatch.setattr("src.config_loader.ConfigLoader.get_provider_config", lambda self, key: {
        "id": key, "type": "openai", "model": "selected", "models": ["selected"],
        "supportmode": ["chat"], "baseUrl": "https://example.test/v1", "apiKey": "unused"})
    source = '''import json,sys,time
def emit(frame):
    print(json.dumps(frame), flush=True)
for line in sys.stdin:
    request = json.loads(line)
    command = request["type"]
    emit({"type":"response", "id":request["id"], "command":command,
          "success":True, "data":{"disposition":"started"}})
    if command == "prompt":
        time.sleep(1.1)
        emit({"type":"message_end", "message":{"role":"assistant", "stopReason":"stop",
              "content":[{"type":"text", "text":"completed"}]}})
        emit({"type":"agent_settled", "aborted":False})
'''
    monkeypatch.setattr("src.harness.adapters.resident.command_argv",
                        lambda _: [sys.executable, "-u", "-c", source])
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps({"provider_id": "p", "model": "selected",
                                      "timeout_seconds": 1}), encoding="utf-8")
    cancel = threading.Event()
    context = HarnessContext(str(config_path), str(tmp_path), {"cancel_event": cancel})
    # Bound the test independently of the product request lifetime.
    watchdog = threading.Timer(10, cancel.set)
    adapter = Adapter()
    watchdog.start()
    try:
        assert adapter.run("first", context).text == "completed"
        child = adapter.client
        assert adapter.run("second", context).text == "completed"
        assert adapter.client is child and child.is_alive()
    finally:
        watchdog.cancel()
        adapter.close()
    assert child.process.poll() is not None
