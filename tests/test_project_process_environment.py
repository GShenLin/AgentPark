from __future__ import annotations

import json
import os
import subprocess
import sys
from unittest.mock import patch

import pytest


@pytest.fixture(autouse=True)
def isolated_parent_environment():
    with patch.dict(os.environ):
        yield


def _write_settings(tmp_path, network: object) -> None:
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "config.json").write_text(
        json.dumps({"network": network}),
        encoding="utf-8",
    )


def test_project_proxy_is_applied_to_parent_and_inherited_by_child(monkeypatch, tmp_path):
    from src import project_process_environment
    from src import workspace_settings

    _write_settings(
        tmp_path,
        {
            "httpProxy": "http://127.0.0.1:17891",
            "noProxy": "localhost,127.0.0.1,::1",
        },
    )
    monkeypatch.setattr(workspace_settings, "get_workspace_root", lambda: str(tmp_path))
    monkeypatch.setattr(
        project_process_environment,
        "load_workspace_settings",
        workspace_settings.load_workspace_settings,
    )
    monkeypatch.setenv("LC_ALL", "zh_CN.UTF-8")
    monkeypatch.setenv("GOOGLE_CLOUD_LOCATION", "us-central1")
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy"):
        monkeypatch.delenv(name, raising=False)

    applied = project_process_environment.apply_project_process_environment()
    child = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import json,os;"
                "print(json.dumps({k:os.environ.get(k,'') "
                "for k in ('HTTP_PROXY','HTTPS_PROXY','NO_PROXY','LANG','LC_ALL','LANGUAGE','GOOGLE_CLOUD_LOCATION')}))"
            ),
        ],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )

    assert applied == {
        "HTTP_PROXY": "http://127.0.0.1:17891",
        "HTTPS_PROXY": "http://127.0.0.1:17891",
        "NO_PROXY": "localhost,127.0.0.1,::1",
    }
    expected_locale = {"LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8", "LANGUAGE": "en_US:en"}
    assert all(os.environ[key] == value for key, value in expected_locale.items())
    assert os.environ["GOOGLE_CLOUD_LOCATION"] == "US"
    assert json.loads(child.stdout) == {**applied, **expected_locale, "GOOGLE_CLOUD_LOCATION": "US"}


def test_project_proxy_rejects_invalid_url():
    from src.project_process_environment import read_project_proxy_settings

    with pytest.raises(ValueError, match="absolute http"):
        read_project_proxy_settings({"network": {"httpProxy": "127.0.0.1:17891"}})


def test_missing_project_proxy_preserves_inherited_environment(monkeypatch):
    from src.project_process_environment import apply_project_process_environment

    monkeypatch.setenv("HTTP_PROXY", "http://parent:8080")
    monkeypatch.setenv("HTTPS_PROXY", "http://parent:8080")
    monkeypatch.setenv("NO_PROXY", "localhost")

    applied = apply_project_process_environment({})

    assert applied == {
        "HTTP_PROXY": "http://parent:8080",
        "HTTPS_PROXY": "http://parent:8080",
        "NO_PROXY": "localhost",
    }


@pytest.mark.skipif(os.name != "nt", reason="Windows user proxy policy")
def test_windows_proxy_applied_when_process_has_no_proxy(monkeypatch):
    from src.project_process_environment import apply_project_process_environment
    from src.providers.curl_proxy import CurlProxyPolicy

    for key in ("http_proxy", "https_proxy", "all_proxy", "no_proxy"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("NO_PROXY", "corp.internal")
    monkeypatch.setattr(CurlProxyPolicy, "_WINDOWS_PROXY_CACHE", None)
    monkeypatch.setattr(CurlProxyPolicy, "_read_windows_user_proxy", staticmethod(lambda: "http://localhost:7890"))

    apply_project_process_environment({})
    assert os.environ["HTTP_PROXY"] == os.environ["HTTPS_PROXY"] == "http://localhost:7890"
    assert os.environ["NO_PROXY"] == "corp.internal,localhost,127.0.0.1,::1"
