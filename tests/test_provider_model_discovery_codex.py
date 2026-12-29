import json

import pytest

from src.harness import codex_executable
from src.provider_auth.credentials import ProviderRequestCredentials
from src.provider_model_discovery import discover_provider_models
from src.providers.curl_types import CurlResponse, CurlTransportError


_CODEX_PROVIDER = {
    "type": "openai",
    "authMode": "codex",
}
_REGISTRY = "https://registry.npmjs.org/@openai/codex/latest"
_CODEX_URL = "https://chatgpt.com/backend-api/codex"


@pytest.fixture(autouse=True)
def isolated_cli(tmp_path, monkeypatch):
    monkeypatch.delenv("CODEX_PATH", raising=False)
    monkeypatch.setenv("AGENTPARK_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setattr(codex_executable, "resolve_command", lambda name: name)
    monkeypatch.setattr(codex_executable, "find_executable", lambda command: None)


@pytest.mark.parametrize("mode", ["codex", "oauth"])
@pytest.mark.parametrize("override", [True, False])
def test_installed_cli_only_supplies_version_and_account_stays_bound(monkeypatch, mode, override):
    binary = "custom-codex" if override else "codex"
    if override:
        monkeypatch.setenv("CODEX_PATH", binary)
    commands = []
    urls = []

    def cli(argv, *, cwd, env, timeout):
        assert argv == [binary, "--version"]
        assert timeout == 3
        commands.append(argv)
        return "codex-cli 0.177.4\n"

    def credentials(provider):
        assert provider["authAccountId"] == "bound"
        return ProviderRequestCredentials(_CODEX_URL, {"Authorization": "Bearer test", "ChatGPT-Account-ID": "expected"})

    def get(self, *, url, headers, timeout_sec):
        assert url == _CODEX_URL + "/models?client_version=0.177.4"
        assert headers == {"Authorization": "Bearer test", "ChatGPT-Account-ID": "expected"}
        urls.append(url)
        return CurlResponse('{"models":[{"slug":"gpt-6.3-astra"}]}', 200)

    monkeypatch.setattr(codex_executable, "find_executable", lambda command: codex_executable.CodexExecutable(command))
    monkeypatch.setattr(codex_executable, "run_process", cli)
    monkeypatch.setattr("src.provider_model_discovery.resolve_provider_request_credentials", credentials)
    monkeypatch.setattr("src.providers.curl_transport.CurlHttpTransport.request", get)
    result = discover_provider_models({**_CODEX_PROVIDER, "authMode": mode, "authAccountId": "bound"}, timeout_seconds=3)
    assert result["supported"] is True
    assert result["client_version_source"] == "local_cli" and result["client_version"] == "0.177.4"
    assert result["model_ids"] == ["gpt-6.3-astra"]
    assert len(urls) == len(commands) == 1


def test_broken_local_version_is_not_silently_replaced(monkeypatch):
    monkeypatch.setattr(codex_executable, "find_executable", lambda command: codex_executable.CodexExecutable(command))
    monkeypatch.setattr(codex_executable, "run_process", lambda *a, **kw: "codex-cli 1.2.3&extra=1")
    monkeypatch.setattr("src.providers.curl_transport.CurlHttpTransport.request", lambda *a, **kw: pytest.fail("network"))
    result = discover_provider_models(_CODEX_PROVIDER, timeout_seconds=1)
    assert not result["supported"] and "Unrecognized Codex version" in result["reason"]
    assert result["client_version_source"] == "local_cli" and "client_version" not in result


@pytest.mark.parametrize("mode", ["codex", "oauth"])
def test_discovery_reads_online_latest_each_time_without_local_cli(monkeypatch, mode):
    versions = iter(["0.162.0", "0.163.0"])
    requested = []
    monkeypatch.setenv("CODEX_CLIENT_VERSION", "0.155.1")

    def unexpected_cli(*args, **kwargs):
        raise AssertionError("Model discovery must not invoke the local CLI")

    monkeypatch.setattr(codex_executable, "run_process", unexpected_cli)

    def registry_request(self, **kwargs):
        assert kwargs["url"] == _REGISTRY
        assert kwargs["timeout_sec"] == 2
        assert kwargs["headers"] == {"Accept": "application/json", "Cache-Control": "no-cache"}
        return CurlResponse(json.dumps({"name": "@openai/codex", "version": next(versions)}), 200)

    monkeypatch.setattr("src.providers.curl_transport.CurlHttpTransport.request", registry_request)
    monkeypatch.setattr(
        "src.provider_model_discovery.resolve_provider_request_credentials",
        lambda provider: ProviderRequestCredentials(
            base_url="https://chatgpt.com/backend-api/codex",
            headers={"Authorization": "Bearer test"},
        ),
    )

    def model_request(self, *, url, headers, timeout_sec, marker):
        requested.append(url)
        assert headers["Authorization"] == "Bearer test"
        return CurlResponse('{"models":[{"slug":"gpt-6.1-sol"}]}', 200)

    monkeypatch.setattr("src.providers.curl_transport.CurlHttpTransport._curl_get_text_once_raw", model_request)
    for _ in range(2):
        result = discover_provider_models(
            {**_CODEX_PROVIDER, "authMode": mode, "authAccountId": "bound", "codexClientVersion": "0.155.1"}, timeout_seconds=2,
        )
        assert result["supported"] is True
        assert result["client_version_source"] == "npm"
        assert result["model_ids"] == ["gpt-6.1-sol"]
    assert requested == [
        f"https://chatgpt.com/backend-api/codex/models?client_version={version}"
        for version in ("0.162.0", "0.163.0")
    ]


@pytest.mark.parametrize("response, reason", [
    (CurlResponse("unavailable", 503), "HTTP 503"),
    (CurlResponse("not json", 200), "Cannot fetch latest Codex version"),
    (CurlResponse("[]", 200), "package @openai/codex"),
    (CurlResponse('{"name":"other","version":"0.162.0"}', 200), "package @openai/codex"),
    (CurlResponse('{"name":"@openai/codex"}', 200), "stable Codex version"),
    (CurlResponse('{"name":"@openai/codex","version":162}', 200), "stable Codex version"),
    (CurlResponse('{"name":"@openai/codex","version":"0.162.0-alpha.1"}', 200), "stable Codex version"),
    (CurlResponse('{"name":"@openai/codex","version":"0.162.0&extra=1"}', 200), "stable Codex version"),
    (CurlTransportError("connection timed out"), "connection timed out"),
])
def test_registry_failure_is_reported_without_model_request(monkeypatch, response, reason):
    def registry_request(self, **kwargs):
        if isinstance(response, Exception):
            raise response
        return response

    def unexpected_credentials(provider):
        raise AssertionError("Do not authenticate or query models after registry failure")

    monkeypatch.setattr("src.providers.curl_transport.CurlHttpTransport.request", registry_request)
    monkeypatch.setattr("src.provider_model_discovery.resolve_provider_request_credentials", unexpected_credentials)
    result = discover_provider_models(_CODEX_PROVIDER, timeout_seconds=1)
    assert result["supported"] is False
    assert _REGISTRY in result["reason"]
    assert reason in result["reason"]
    assert result["model_ids"] == []
    assert result["endpoint"] == ""


def test_api_key_provider_does_not_query_codex_registry(monkeypatch):
    def unexpected_registry(self, **kwargs):
        raise AssertionError("API key model discovery must not query the Codex version")

    monkeypatch.setattr("src.providers.curl_transport.CurlHttpTransport.request", unexpected_registry)
    monkeypatch.setattr("src.provider_model_discovery.local_client_version", unexpected_registry)
    monkeypatch.setattr(
        "src.providers.curl_transport.CurlHttpTransport._curl_get_text_once_raw",
        lambda self, **kwargs: CurlResponse('{"data":[{"id":"example-model"}]}', 200),
    )
    result = discover_provider_models(
        {"type": "openai", "apiKey": "test", "baseUrl": "https://example.test/v1"},
        timeout_seconds=1,
    )
    assert result["supported"] is True
    assert result["endpoint"] == "https://example.test/v1/models"


def test_codex_custom_models_url_override_queries_override_directly(monkeypatch):
    def unexpected_registry(self, **kwargs):
        raise AssertionError("Custom modelsUrl override must not query the Codex version registry")

    monkeypatch.setattr("src.providers.curl_transport.CurlHttpTransport.request", unexpected_registry)
    monkeypatch.setattr("src.provider_model_discovery.local_client_version", unexpected_registry)
    monkeypatch.setattr(
        "src.provider_model_discovery.resolve_provider_request_credentials",
        lambda provider: ProviderRequestCredentials(
            base_url=_CODEX_URL,
            headers={"Authorization": "Bearer test", "ChatGPT-Account-ID": "acct-1"},
        ),
    )

    seen_urls = []

    def model_request(self, *, url, headers, timeout_sec, marker):
        seen_urls.append(url)
        assert headers["Authorization"] == "Bearer test"
        return CurlResponse('{"data":[{"id":"custom-codex-model"}]}', 200)

    monkeypatch.setattr("src.providers.curl_transport.CurlHttpTransport._curl_get_text_once_raw", model_request)
    result = discover_provider_models(
        {
            **_CODEX_PROVIDER,
            "authAccountId": "bound",
            "modelsUrl": "https://proxy.example.test/custom/models",
        },
        timeout_seconds=2,
    )
    assert result["supported"] is True
    assert result["source"] == "api"
    assert result["endpoint"] == "https://proxy.example.test/custom/models"
    assert result["model_ids"] == ["custom-codex-model"]
    assert seen_urls == ["https://proxy.example.test/custom/models"]
