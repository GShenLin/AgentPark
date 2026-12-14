import json


class _FakeResponse:
    def __init__(self, body='{"ok": true}', status_code=200):
        self.body = body
        self.status_code = status_code


def test_provider_limit_probe_writes_unsupported_features(monkeypatch, tmp_path):
    from src import workspace_settings
    from src.provider_limits.provider_limit_probe import run_provider_limit_tests

    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "modelProvider.json").write_text(
        json.dumps(
            {
                "providers": {
                    "demo": {
                        "type": "openai",
                        "apiKey": "test-key",
                        "baseUrl": "https://example.test/v1",
                        "model": "demo-model",
                        "responsesApi": True,
                        "responsesReplayReasoningItems": False,
                        "toolResultSubmissionMaxChars": 50000,
                        "toolContextCompactionEnabled": False,
                        "toolContextCompactionEveryToolCalls": 10,
                        "toolContextCompactionInputTokens": 0,
                        "toolContextCompactionCurrentInputTokens": 0,
                        "toolContextCompactionOutputTokens": 0,
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    (config_dir / "ProviderLimit.json").write_text(
        json.dumps(
            {
                "schema_version": 4,
                "providers": {
                    "demo": {
                        "provider_id": "demo",
                        "available_model_ids": ["demo-model", "manual-model"],
                        "manual_model_ids": ["manual-model"],
                        "model_discovery": {"supported": True},
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENTPARK_CONFIG_PATH", str(config_dir / "modelProvider.json"))
    monkeypatch.setattr(workspace_settings, "get_workspace_root", lambda: str(tmp_path))

    def fake_curl_post_once_raw(self, *, url, headers, payload_json, timeout_sec, marker, no_buffer=False):
        _ = self, headers, timeout_sec, marker, no_buffer
        if "/responses" in url and '"effort": "max"' in payload_json:
            return _FakeResponse('{"error":{"message":"unsupported effort"}}', 400)
        return _FakeResponse()

    monkeypatch.setattr("src.providers.curl_transport.CurlHttpTransport._curl_post_once_raw", fake_curl_post_once_raw)

    result = run_provider_limit_tests(timeout_seconds=1)

    assert result["path"].endswith("ProviderLimit.json")
    provider = result["providers"]["demo"]
    assert provider["accessible"] is True
    assert provider["test_channel"] == "responses"
    assert provider["test_endpoint"] == "https://example.test/v1/responses"
    assert set(provider["channels"]) == {"chat_completions", "responses"}
    responses = provider["channels"]["responses"]
    assert responses["features"]["responses_api"]["supported"] is True
    assert responses["features"]["thinking"]["supported"] is False
    assert "does not send thinking" in responses["features"]["thinking"]["reason"]
    assert responses["features"]["reasoning_effort"]["values"]["max"]["supported"] is False
    assert responses["unsupported"]["reasoning_effort"]["max"].startswith("HTTP 400")
    saved = json.loads((config_dir / "ProviderLimit.json").read_text(encoding="utf-8"))
    assert saved["providers"]["demo"]["provider_id"] == "demo"
    assert saved["providers"]["demo"]["available_model_ids"] == ["demo-model", "manual-model"]
    assert saved["providers"]["demo"]["manual_model_ids"] == ["manual-model"]
    assert saved["status"] == "finished"
    assert saved["completed_providers"] == 1
    assert saved["total_providers"] == 1


def test_provider_limit_probe_automatically_tests_openai_chat_and_responses_channels(monkeypatch, tmp_path):
    from src import workspace_settings
    from src.provider_limits.provider_limit_probe import run_provider_limit_tests

    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "modelProvider.json").write_text(
        json.dumps(
            {
                "providers": {
                    "demo": {
                        "type": "openai",
                        "apiKey": "test-key",
                        "baseUrl": "https://example.test/v1/responses",
                        "model": "demo-model",
                        "responsesApi": True,
                        "responsesReplayReasoningItems": False,
                        "toolResultSubmissionMaxChars": 50000,
                        "toolContextCompactionEnabled": False,
                        "toolContextCompactionEveryToolCalls": 10,
                        "toolContextCompactionInputTokens": 0,
                        "toolContextCompactionCurrentInputTokens": 0,
                        "toolContextCompactionOutputTokens": 0,
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENTPARK_CONFIG_PATH", str(config_dir / "modelProvider.json"))
    monkeypatch.setattr(workspace_settings, "get_workspace_root", lambda: str(tmp_path))
    observed = []

    def fake_curl_post_once_raw(self, *, url, headers, payload_json, timeout_sec, marker, no_buffer=False):
        _ = self, headers, timeout_sec, marker, no_buffer
        observed.append((url, json.loads(payload_json)))
        return _FakeResponse()

    monkeypatch.setattr("src.providers.curl_transport.CurlHttpTransport._curl_post_once_raw", fake_curl_post_once_raw)

    result = run_provider_limit_tests(timeout_seconds=1)
    provider = result["providers"]["demo"]
    chat_provider = provider["channels"]["chat_completions"]
    responses_provider = provider["channels"]["responses"]

    assert result["test_mode"] == "all_channels"
    assert chat_provider["test_endpoint"] == "https://example.test/v1/chat/completions"
    assert responses_provider["test_endpoint"] == "https://example.test/v1/responses"
    assert {url for url, _payload in observed} == {
        "https://example.test/v1/chat/completions",
        "https://example.test/v1/responses",
    }
    chat_payloads = [payload for url, payload in observed if url.endswith("/chat/completions")]
    responses_payloads = [payload for url, payload in observed if url.endswith("/responses")]
    assert all("messages" in payload and "input" not in payload for payload in chat_payloads)
    assert any(payload.get("thinking") == {"type": "disabled"} for payload in chat_payloads)
    assert all("input" in payload and "messages" not in payload for payload in responses_payloads)
    assert not any("thinking" in payload for payload in responses_payloads)


def test_provider_limit_probe_tests_deepseek_chat_and_responses_contracts(monkeypatch, tmp_path):
    from src import workspace_settings
    from src.provider_limits.provider_limit_probe import run_provider_limit_tests

    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "modelProvider.json").write_text(
        json.dumps(
            {
                "providers": {
                    "deepseek-demo": {
                        "type": "deepseek",
                        "apiKey": "test-key",
                        "baseUrl": "https://api.deepseek.test",
                        "model": "deepseek-test",
                        "responsesApi": False,
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENTPARK_CONFIG_PATH", str(config_dir / "modelProvider.json"))
    monkeypatch.setattr(workspace_settings, "get_workspace_root", lambda: str(tmp_path))
    observed = []

    def fake_curl_post_once_raw(self, *, url, headers, payload_json, timeout_sec, marker, no_buffer=False):
        _ = self, headers, timeout_sec, marker, no_buffer
        observed.append((url, json.loads(payload_json)))
        return _FakeResponse()

    monkeypatch.setattr("src.providers.curl_transport.CurlHttpTransport._curl_post_once_raw", fake_curl_post_once_raw)

    result = run_provider_limit_tests(timeout_seconds=1)
    provider = result["providers"]["deepseek-demo"]

    assert provider["test_channel"] == "chat_completions"
    assert set(provider["channels"]) == {"chat_completions", "responses"}
    assert {url for url, _payload in observed} == {
        "https://api.deepseek.test/chat/completions",
        "https://api.deepseek.test/responses",
    }
    assert any(
        url.endswith("/chat/completions") and payload.get("thinking") == {"type": "disabled"}
        for url, payload in observed
    )
    assert any(url.endswith("/responses") and "input" in payload for url, payload in observed)


def test_provider_limit_probe_tests_grok_chat_and_responses_contracts(monkeypatch, tmp_path):
    from src import workspace_settings
    from src.provider_limits.provider_limit_probe import run_provider_limit_tests

    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "modelProvider.json").write_text(
        json.dumps(
            {
                "providers": {
                    "grok-demo": {
                        "type": "grok",
                        "apiKey": "test-key",
                        "baseUrl": "https://api.x.ai/v1/responses",
                        "model": "grok-4.5",
                        "responsesApi": True,
                        "reasoningEffort": "high",
                        "responsesReplayReasoningItems": False,
                        "toolResultSubmissionMaxChars": 50000,
                        "toolContextCompactionEnabled": False,
                        "toolContextCompactionEveryToolCalls": 10,
                        "toolContextCompactionInputTokens": 0,
                        "toolContextCompactionCurrentInputTokens": 0,
                        "toolContextCompactionOutputTokens": 0,
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENTPARK_CONFIG_PATH", str(config_dir / "modelProvider.json"))
    monkeypatch.setattr(workspace_settings, "get_workspace_root", lambda: str(tmp_path))
    observed = []

    def fake_curl_post_once_raw(self, *, url, headers, payload_json, timeout_sec, marker, no_buffer=False):
        _ = self, headers, timeout_sec, marker, no_buffer
        observed.append((url, json.loads(payload_json)))
        return _FakeResponse()

    monkeypatch.setattr("src.providers.curl_transport.CurlHttpTransport._curl_post_once_raw", fake_curl_post_once_raw)

    result = run_provider_limit_tests(timeout_seconds=1)
    provider = result["providers"]["grok-demo"]
    chat = provider["channels"]["chat_completions"]
    responses = provider["channels"]["responses"]

    assert provider["accessible"] is True
    assert provider["test_channel"] == "responses"
    assert set(provider["channels"]) == {"chat_completions", "responses"}
    assert chat["test_endpoint"] == "https://api.x.ai/v1/chat/completions"
    assert responses["test_endpoint"] == "https://api.x.ai/v1/responses"
    assert chat["features"]["responses_api"]["supported"] is False
    assert responses["features"]["responses_api"]["supported"] is True
    assert responses["features"]["web_search"]["supported"] is True
    assert responses["features"]["thinking"]["supported"] is False
    assert chat["features"]["reasoning_effort"]["supported_values"] == ["low", "medium", "high", "xhigh"]
    assert responses["features"]["reasoning_effort"]["supported_values"] == ["low", "medium", "high", "xhigh"]
    assert responses["features"]["reasoning_effort"]["values"]["xhigh"]["supported"] is True

    chat_payloads = [payload for url, payload in observed if url.endswith("/chat/completions")]
    responses_payloads = [payload for url, payload in observed if url.endswith("/responses")]
    assert all("messages" in payload and "input" not in payload for payload in chat_payloads)
    assert all("input" in payload and "messages" not in payload for payload in responses_payloads)
    assert {payload["reasoning_effort"] for payload in chat_payloads if "reasoning_effort" in payload} == {
        "low",
        "medium",
        "high",
        "xhigh",
    }
    assert {payload["reasoning"]["effort"] for payload in responses_payloads if "reasoning" in payload} == {
        "low",
        "medium",
        "high",
        "xhigh",
    }
    assert any(payload.get("tools") == [{"type": "web_search"}] for payload in responses_payloads)
    assert not any("thinking" in payload for _url, payload in observed)


def test_provider_limit_probe_uses_codex_oauth_for_responses_channel(monkeypatch, tmp_path):
    from src import workspace_settings
    from src.provider_auth.credentials import ProviderRequestCredentials
    from src.provider_limits.provider_limit_probe import run_provider_limit_tests

    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "modelProvider.json").write_text(
        json.dumps(
            {
                "providers": {
                    "oauth-demo": {
                        "type": "openai",
                        "authMode": "codex",
                        "baseUrl": "https://chatgpt.com/backend-api/codex",
                        "model": "gpt-test",
                        "responsesApi": True,
                        "responsesReplayReasoningItems": True,
                        "toolResultSubmissionMaxChars": 50000,
                        "toolContextCompactionEnabled": False,
                        "toolContextCompactionEveryToolCalls": 10,
                        "toolContextCompactionInputTokens": 0,
                        "toolContextCompactionCurrentInputTokens": 0,
                        "toolContextCompactionOutputTokens": 0,
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENTPARK_CONFIG_PATH", str(config_dir / "modelProvider.json"))
    monkeypatch.setattr(workspace_settings, "get_workspace_root", lambda: str(tmp_path))
    monkeypatch.setattr(
        "src.provider_limits.provider_limit_probe.resolve_provider_request_credentials",
        lambda _config: ProviderRequestCredentials(
            base_url="https://chatgpt.com/backend-api/codex",
            headers={
                "Authorization": "Bearer oauth-token",
                "ChatGPT-Account-ID": "account-id",
            },
        ),
    )
    observed = []

    def fake_curl_post_once_raw(self, *, url, headers, payload_json, timeout_sec, marker, no_buffer=False):
        _ = self, timeout_sec, marker, no_buffer
        observed.append((url, headers, json.loads(payload_json)))
        return _FakeResponse()

    monkeypatch.setattr("src.providers.curl_transport.CurlHttpTransport._curl_post_once_raw", fake_curl_post_once_raw)

    result = run_provider_limit_tests(timeout_seconds=1)
    provider = result["providers"]["oauth-demo"]

    assert provider["accessible"] is True
    assert provider["test_channel"] == "responses"
    assert set(provider["channels"]) == {"responses"}
    assert {url for url, _headers, _payload in observed} == {
        "https://chatgpt.com/backend-api/codex/responses",
    }
    assert all(headers["Authorization"] == "Bearer oauth-token" for _url, headers, _payload in observed)
    assert all(headers["ChatGPT-Account-ID"] == "account-id" for _url, headers, _payload in observed)
    assert all("input" in payload for url, _headers, payload in observed if url.endswith("/responses"))


def test_provider_limit_probe_keeps_network_failures_out_of_unsupported(monkeypatch, tmp_path):
    from src import workspace_settings
    from src.provider_limits.provider_limit_probe import run_provider_limit_tests
    from src.providers.curl_transport import CurlTransportError

    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "modelProvider.json").write_text(
        json.dumps(
            {
                "providers": {
                    "demo": {
                        "type": "openai",
                        "apiKey": "test-key",
                        "baseUrl": "https://example.test/v1",
                        "model": "demo-model",
                        "responsesApi": True,
                        "responsesReplayReasoningItems": False,
                        "toolResultSubmissionMaxChars": 50000,
                        "toolContextCompactionEnabled": False,
                        "toolContextCompactionEveryToolCalls": 10,
                        "toolContextCompactionInputTokens": 0,
                        "toolContextCompactionCurrentInputTokens": 0,
                        "toolContextCompactionOutputTokens": 0,
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENTPARK_CONFIG_PATH", str(config_dir / "modelProvider.json"))
    monkeypatch.setattr(workspace_settings, "get_workspace_root", lambda: str(tmp_path))

    def fail_curl(*_args, **_kwargs):
        raise CurlTransportError("connection timed out")

    monkeypatch.setattr("src.providers.curl_transport.CurlHttpTransport._curl_post_once_raw", fail_curl)

    result = run_provider_limit_tests(timeout_seconds=1)
    provider = result["providers"]["demo"]

    assert provider["accessible"] is False
    assert provider["status"] == "unavailable"
    for channel in provider["channels"].values():
        assert channel["features"]["access"]["outcome"] == "unreachable"
        assert "access" not in channel["unsupported"]
        assert "access" in channel["inconclusive"]
        assert channel["features"]["reasoning_effort"]["outcome"] == "not_tested"
        assert "reasoning_effort" not in channel["unsupported"]


def test_provider_limit_http_classifies_http_failures(monkeypatch):
    from src.provider_limits.provider_limit_http import post_json_probe

    monkeypatch.setattr(
        "src.providers.curl_transport.CurlHttpTransport._curl_post_once_raw",
        lambda *_args, **_kwargs: _FakeResponse('{"error":"busy"}', 429),
    )
    rate_limited = post_json_probe("https://example.test", {}, {}, timeout_seconds=1)
    monkeypatch.setattr(
        "src.providers.curl_transport.CurlHttpTransport._curl_post_once_raw",
        lambda *_args, **_kwargs: _FakeResponse('{"error":"bad field"}', 400),
    )
    unsupported = post_json_probe("https://example.test", {}, {}, timeout_seconds=1)

    assert rate_limited.outcome == "rate_limited"
    assert rate_limited.conclusively_unsupported is False
    assert unsupported.outcome == "unsupported"
    assert unsupported.conclusively_unsupported is True


def test_provider_limit_probe_tests_claude_native_messages_features(monkeypatch, tmp_path):
    from src import workspace_settings
    from src.provider_limits.provider_limit_probe import run_provider_limit_tests

    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "modelProvider.json").write_text(
        json.dumps(
            {
                "providers": {
                    "claude-demo": {
                        "type": "claude",
                        "apiKey": "test-key",
                        "baseUrl": "https://api.anthropic.test/v1",
                        "model": "claude-demo-model",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENTPARK_CONFIG_PATH", str(config_dir / "modelProvider.json"))
    monkeypatch.setattr(workspace_settings, "get_workspace_root", lambda: str(tmp_path))
    observed_payloads = []

    def fake_curl_post_once_raw(self, *, url, headers, payload_json, timeout_sec, marker, no_buffer=False):
        _ = self, headers, timeout_sec, marker, no_buffer
        observed_payloads.append((url, json.loads(payload_json)))
        if '"type": "adaptive"' in payload_json:
            return _FakeResponse('{"error":{"message":"unsupported adaptive thinking"}}', 400)
        return _FakeResponse()

    monkeypatch.setattr("src.providers.curl_transport.CurlHttpTransport._curl_post_once_raw", fake_curl_post_once_raw)

    result = run_provider_limit_tests(timeout_seconds=1)

    provider = result["providers"]["claude-demo"]
    assert provider["accessible"] is True
    assert provider["features"]["responses_api"]["supported"] is False
    assert provider["features"]["web_search"]["supported"] is True
    assert provider["features"]["thinking"]["supported"] is True
    assert provider["features"]["thinking"]["values"]["enabled"]["supported"] is True
    assert provider["features"]["thinking"]["values"]["auto"]["supported"] is False
    assert provider["features"]["reasoning_effort"]["values"]["high"]["supported"] is True
    assert provider["features"]["reasoning_effort"]["values"]["xhigh"]["supported"] is True
    assert provider["features"]["reasoning_effort"]["values"]["max"]["supported"] is True
    assert provider["unsupported"]["thinking"]["auto"].startswith("HTTP 400")
    assert {url for url, _payload in observed_payloads} == {"https://api.anthropic.test/v1/messages"}
    assert any(payload.get("output_config") == {"effort": "high"} for _url, payload in observed_payloads)
    assert any(payload.get("output_config") == {"effort": "xhigh"} for _url, payload in observed_payloads)
    assert any(payload.get("output_config") == {"effort": "max"} for _url, payload in observed_payloads)
    assert any(payload.get("tools") == [{"type": "web_search_20250305", "name": "web_search"}] for _url, payload in observed_payloads)
    assert not any("/responses" in url for url, _payload in observed_payloads)


def test_provider_limit_probe_tests_doubao_ark_responses_features(monkeypatch, tmp_path):
    from src import workspace_settings
    from src.provider_limits.provider_limit_probe import run_provider_limit_tests

    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "modelProvider.json").write_text(
        json.dumps(
            {
                "providers": {
                    "doubao-demo": {
                        "type": "doubao",
                        "apiKey": "test-key",
                        "baseUrl": "https://ark.test/api/v3",
                        "model": "doubao-demo-model",
                        "responsesApi": True,
                        "toolResultSubmissionMaxChars": 50000,
                        "toolContextCompactionEnabled": False,
                        "toolContextCompactionEveryToolCalls": 10,
                        "toolContextCompactionInputTokens": 0,
                        "toolContextCompactionCurrentInputTokens": 0,
                        "toolContextCompactionOutputTokens": 0,
                        "webSearchMaxKeyword": 2,
                        "webSearchLimit": 3,
                        "webSearchSources": ["toutiao"],
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENTPARK_CONFIG_PATH", str(config_dir / "modelProvider.json"))
    monkeypatch.setattr(workspace_settings, "get_workspace_root", lambda: str(tmp_path))
    observed_payloads = []

    def fake_curl_post_once_raw(self, *, url, headers, payload_json, timeout_sec, marker, no_buffer=False):
        _ = self, headers, timeout_sec, marker, no_buffer
        payload = json.loads(payload_json)
        observed_payloads.append((url, payload))
        if payload.get("thinking", {}).get("type") == "auto":
            return _FakeResponse('{"error":{"message":"unsupported auto thinking"}}', 400)
        if payload.get("reasoning", {}).get("effort") in {"xhigh", "max"}:
            return _FakeResponse('{"error":{"message":"unknown effort"}}', 400)
        return _FakeResponse()

    monkeypatch.setattr("src.providers.curl_transport.CurlHttpTransport._curl_post_once_raw", fake_curl_post_once_raw)

    result = run_provider_limit_tests(timeout_seconds=1)

    provider = result["providers"]["doubao-demo"]
    assert provider["accessible"] is True
    assert provider["features"]["responses_api"]["supported"] is True
    assert provider["features"]["web_search"]["supported"] is True
    assert provider["features"]["thinking"]["values"]["enabled"]["supported"] is True
    assert provider["features"]["thinking"]["values"]["auto"]["supported"] is False
    assert provider["features"]["reasoning_effort"]["values"]["high"]["supported"] is True
    assert provider["features"]["reasoning_effort"]["values"]["xhigh"]["supported"] is False
    assert {url for url, _payload in observed_payloads} == {
        "https://ark.test/api/v3/chat/completions",
        "https://ark.test/api/v3/responses",
    }
    assert any(payload.get("tools") == [{"type": "web_search", "max_keyword": 2, "limit": 3, "sources": ["toutiao"]}] for _url, payload in observed_payloads)
    assert any(payload.get("thinking") == {"type": "enabled"} for _url, payload in observed_payloads)
    assert any(payload.get("reasoning") == {"effort": "high"} for _url, payload in observed_payloads)
    assert any("/chat/completions" in url for url, _payload in observed_payloads)


def test_provider_limit_probe_records_missing_required_config(monkeypatch, tmp_path):
    from src import workspace_settings
    from src.provider_limits.provider_limit_probe import run_provider_limit_tests

    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "modelProvider.json").write_text(
        json.dumps({"providers": {"bad": {"type": "openai", "baseUrl": "https://example.test/v1", "model": "x"}}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENTPARK_CONFIG_PATH", str(config_dir / "modelProvider.json"))
    monkeypatch.setattr(workspace_settings, "get_workspace_root", lambda: str(tmp_path))

    result = run_provider_limit_tests(timeout_seconds=1)

    provider = result["providers"]["bad"]
    assert provider["accessible"] is False
    assert provider["status"] == "unavailable"
    assert "apiKey" in provider["access_error"]


def test_provider_limit_probe_updates_file_after_each_provider(monkeypatch, tmp_path):
    from src import workspace_settings
    from src.provider_limits.provider_limit_probe import run_provider_limit_tests

    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "modelProvider.json").write_text(
        json.dumps(
            {
                "providers": {
                    "first": {"type": "openai", "baseUrl": "https://example.test/v1", "model": "x"},
                    "second": {"type": "openai", "baseUrl": "https://example.test/v1", "model": "y"},
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENTPARK_CONFIG_PATH", str(config_dir / "modelProvider.json"))
    monkeypatch.setattr(workspace_settings, "get_workspace_root", lambda: str(tmp_path))

    observed_snapshots = []

    def on_progress(payload):
        if payload.get("provider_id") == "first" and payload.get("status") == "finished":
            saved = json.loads((config_dir / "ProviderLimit.json").read_text(encoding="utf-8"))
            observed_snapshots.append(saved)

    result = run_provider_limit_tests(timeout_seconds=1, progress_callback=on_progress)

    assert observed_snapshots
    first_snapshot = observed_snapshots[0]
    assert first_snapshot["status"] == "running"
    assert first_snapshot["completed_providers"] == 1
    assert first_snapshot["total_providers"] == 2
    assert list(first_snapshot["providers"].keys()) == ["first"]
    assert result["status"] == "finished"
    assert result["completed_providers"] == 2


def test_provider_model_discovery_writes_available_models(monkeypatch, tmp_path):
    from src import workspace_settings
    from src.provider_model_discovery import run_provider_model_discovery

    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "modelProvider.json").write_text(
        json.dumps(
            {
                "providers": {
                    "demo": {
                        "type": "openai",
                        "apiKey": "test-key",
                        "baseUrl": "https://example.test/v1",
                        "model": "demo-model",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    (config_dir / "ProviderLimit.json").write_text(
        json.dumps(
            {
                "schema_version": 4,
                "providers": {
                    "demo": {
                        "provider_id": "demo",
                        "manual_model_ids": ["manual-model"],
                        "available_model_ids": ["manual-model"],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENTPARK_CONFIG_PATH", str(config_dir / "modelProvider.json"))
    monkeypatch.setattr(workspace_settings, "get_workspace_root", lambda: str(tmp_path))

    def fake_curl_get_text_once_raw(self, *, url, headers, timeout_sec, marker):
        _ = self, headers, timeout_sec, marker
        assert url == "https://example.test/v1/models"
        return _FakeResponse(json.dumps({"data": [{"id": "demo-model"}, {"id": "next-model"}]}))

    monkeypatch.setattr("src.providers.curl_transport.CurlHttpTransport._curl_get_text_once_raw", fake_curl_get_text_once_raw)

    result = run_provider_model_discovery(timeout_seconds=1)

    provider = result["providers"]["demo"]
    assert "accessible" not in provider
    assert provider["available_model_ids"] == ["demo-model", "next-model", "manual-model"]
    assert provider["manual_model_ids"] == ["manual-model"]
    assert provider["model_discovery"]["supported"] is True
    assert result["model_refresh_status"] == "finished"
    saved = json.loads((config_dir / "ProviderLimit.json").read_text(encoding="utf-8"))
    assert saved["providers"]["demo"]["available_model_ids"] == [
        "demo-model",
        "next-model",
        "manual-model",
    ]


def test_provider_model_discovery_strips_gemini_model_prefix(monkeypatch, tmp_path):
    from src import workspace_settings
    from src.provider_model_discovery import run_provider_model_discovery

    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "modelProvider.json").write_text(
        json.dumps(
            {
                "providers": {
                    "gem": {
                        "type": "gemini",
                        "apiKey": "test-key",
                        "baseUrl": "https://generativelanguage.googleapis.com/v1beta",
                        "model": "gemini-3-pro-preview",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENTPARK_CONFIG_PATH", str(config_dir / "modelProvider.json"))
    monkeypatch.setattr(workspace_settings, "get_workspace_root", lambda: str(tmp_path))

    def fake_curl_get_text_once_raw(self, *, url, headers, timeout_sec, marker):
        _ = self, url, headers, timeout_sec, marker
        return _FakeResponse(json.dumps({"models": [{"name": "models/gemini-3-pro-preview"}]}))

    monkeypatch.setattr("src.providers.curl_transport.CurlHttpTransport._curl_get_text_once_raw", fake_curl_get_text_once_raw)

    result = run_provider_model_discovery(timeout_seconds=1)

    assert result["providers"]["gem"]["available_model_ids"] == ["gemini-3-pro-preview"]


def test_provider_model_discovery_supports_grok_models_endpoint(monkeypatch, tmp_path):
    from src import workspace_settings
    from src.provider_model_discovery import run_provider_model_discovery

    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "modelProvider.json").write_text(
        json.dumps(
            {
                "providers": {
                    "grok": {
                        "type": "grok",
                        "apiKey": "test-key",
                        "baseUrl": "https://api.x.ai/v1",
                        "model": "grok-4.5",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENTPARK_CONFIG_PATH", str(config_dir / "modelProvider.json"))
    monkeypatch.setattr(workspace_settings, "get_workspace_root", lambda: str(tmp_path))

    def fake_curl_get_text_once_raw(self, *, url, headers, timeout_sec, marker):
        _ = self, headers, timeout_sec, marker
        assert url == "https://api.x.ai/v1/models"
        return _FakeResponse(json.dumps({"data": [{"id": "grok-4.5"}]}))

    monkeypatch.setattr("src.providers.curl_transport.CurlHttpTransport._curl_get_text_once_raw", fake_curl_get_text_once_raw)

    result = run_provider_model_discovery(timeout_seconds=1)

    provider = result["providers"]["grok"]
    assert provider["available_model_ids"] == ["grok-4.5"]
    assert provider["model_discovery"]["supported"] is True
    assert provider["test_channel"] == "chat_completions"
