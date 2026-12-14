import json
import logging
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.remote_worker import app, launcher
from src.remote_worker.endpoint import RegistrationEndpoint


@pytest.fixture
def startup(monkeypatch):
    monkeypatch.setattr(app, "initialize_runtime_environment", lambda: None)
    monkeypatch.setattr(app, "_configure_logging", lambda _: logging.getLogger(__name__))
    endpoint = Mock(return_value=RegistrationEndpoint("runtime", "http://192.0.2.10:8788"))
    monkeypatch.setattr(launcher, "resolve_endpoint", endpoint)
    monkeypatch.setattr(launcher.RemoteWorkerClient, "run_forever", lambda _: None)
    return endpoint


@pytest.mark.parametrize("address", ["", "192.0.2.10"])
def test_gui_autoconnects_only_with_a_saved_address(tmp_path, startup, monkeypatch, address):
    settings_path = tmp_path / "settings.json"
    if address:
        settings = launcher.RemoteSettings(server_address=address, display_name="Worker", workspace=str(tmp_path))
        settings_path.write_text(settings.model_dump_json(), encoding="utf-8")
    root = Mock()
    tk = SimpleNamespace(Tk=lambda: root, StringVar=Mock(), filedialog=Mock(), messagebox=Mock(), ttk=Mock())
    monkeypatch.setitem(sys.modules, "tkinter", tk)

    assert app.main(["--state-directory", str(tmp_path)]) == 0

    assert tk.StringVar.call_args_list[1].kwargs["value"] == address
    assert [call.args[0] for call in root.after.call_args_list] == ([0, 500] if address else [500])
    startup.assert_not_called()
    assert settings_path.exists() == bool(address)


@pytest.mark.parametrize("server_args", [[], ["--server", ""], ["--server", "  "]])
def test_unconfigured_headless_worker_requires_address(tmp_path, startup, capsys, server_args):
    assert app.main(["--headless", "--state-directory", str(tmp_path), *server_args]) == 1
    assert "请填写服务器地址。" in capsys.readouterr().err
    startup.assert_not_called()
    assert not (tmp_path / "settings.json").exists()


def test_headless_worker_uses_explicit_and_saved_addresses(tmp_path, startup):
    settings_path = tmp_path / "settings.json"
    args = ["--headless", "--state-directory", str(tmp_path), "--workspace", str(tmp_path)]
    assert app.main([*args, "--server", "192.0.2.10"]) == 0
    startup.assert_called_once_with("192.0.2.10")
    assert json.loads(settings_path.read_text(encoding="utf-8"))["server_address"] == "192.0.2.10"

    startup.reset_mock()
    assert app.main(args) == 0
    startup.assert_called_once_with("192.0.2.10")
