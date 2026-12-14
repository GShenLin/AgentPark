from __future__ import annotations

import json
from datetime import datetime
from datetime import timedelta
from datetime import timezone

from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.cli_provider_runtime.gateway_dispatch import GatewayDispatchResult
from src.public_gateway.billing import monthly_billing
from src.public_gateway.routes import register_public_gateway_routes
from src.public_gateway.service import GatewayAuthorization, PublicGatewayService
from src.public_gateway.usage_stats import GatewayUsageAccumulator
from src.public_gateway.usage_stats import BillingDevice
from src.public_gateway.usage_stats import PublicGatewayUsageStore
from src.public_gateway.usage_stats import extract_gateway_usage


def test_extract_gateway_usage_normalizes_all_non_stream_protocols():
    assert extract_gateway_usage(
        "responses",
        {
            "object": "response",
            "usage": {
                "input_tokens": 10,
                "output_tokens": 4,
                "total_tokens": 14,
                "input_tokens_details": {"cached_tokens": 6},
            },
        },
    ) == {
        "input_tokens": 10,
        "output_tokens": 4,
        "total_tokens": 14,
        "cached_input_tokens": 6,
    }
    assert extract_gateway_usage(
        "chat_completions",
        {"usage": {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10}},
    ) == {"input_tokens": 7, "output_tokens": 3, "total_tokens": 10}
    assert extract_gateway_usage(
        "messages",
        {"type": "message", "usage": {"input_tokens": 8, "output_tokens": 2}},
    ) == {"input_tokens": 8, "output_tokens": 2, "total_tokens": 10}


def test_stream_accumulator_handles_split_frames_and_anthropic_usage_events():
    accumulator = GatewayUsageAccumulator("messages")
    accumulator.consume_stream_chunk(
        b'event: message_start\ndata: {"type":"message_start","message":{"usage":{"input_tokens":12,'
    )
    accumulator.consume_stream_chunk(
        b'"output_tokens":0}}}\n\nevent: message_delta\ndata: {"type":"message_delta",'
        b'"usage":{"output_tokens":5}}\n\n'
    )

    assert accumulator.usage() == {
        "input_tokens": 12,
        "output_tokens": 5,
        "total_tokens": 17,
    }


def test_usage_store_aggregates_by_date_key_name_and_model_and_reports_missing_usage(tmp_path):
    store = PublicGatewayUsageStore(str(tmp_path))
    moment = datetime(2026, 8, 26, 12, 0, tzinfo=timezone(timedelta(hours=8)))
    selected_date = moment.astimezone().date().isoformat()
    records = [
        ("r1", "10.0.0.2", "Work", "public/a", {"input_tokens": 10, "output_tokens": 3}),
        ("r2", "10.0.0.3", "Work", "public/b", {"input_tokens": 4, "output_tokens": 2}),
        ("r3", "10.0.0.2", "Home", "public/a", {}),
    ]
    for request_id, client_ip, key_name, model_id, usage in records:
        store.record_completed(
            request_id=request_id,
            client_ip=client_ip,
            key_name=key_name,
            model_id=model_id,
            protocol="responses",
            usage=usage,
            recorded_at=moment,
        )

    result = store.aggregate(selected_date)

    assert result["totals"] == {
        "requestCount": 3,
        "usageRequestCount": 2,
        "missingUsageRequestCount": 1,
        "inputTokens": 14,
        "outputTokens": 5,
        "totalTokens": 19,
        "cachedInputTokens": 0,
        "cacheWriteInputTokens": 0,
        "reasoningOutputTokens": 0,
    }
    assert [entry["keyName"] for entry in result["groups"]] == ["Work", "Home"]
    assert [model["modelId"] for model in result["groups"][0]["models"]] == [
        "public/a",
        "public/b",
    ]
    assert result["groups"][1]["missingUsageRequestCount"] == 1


def test_public_route_records_usage_for_authenticated_key_name(tmp_path):
    class Service(PublicGatewayService):
        @staticmethod
        def route_metadata(_protocol, _model_id):
            return {
                "providerId": "test-provider",
                "accountId": None,
                "resolvedAccountId": "sample-account",
                "accountProvider": "openai",
                "upstreamModel": "upstream-model",
                "providerType": "openai",
                "authMode": "api_key",
            }

        @staticmethod
        def dispatch(_protocol, _payload, *, provider_id=None, on_route=None):
            if on_route:
                on_route(Service.route_metadata(_protocol, _payload['model']))
            return GatewayDispatchResult(
                status=200,
                content_type="application/json",
                json_body={
                    "object": "response",
                    "usage": {"input_tokens": 9, "output_tokens": 4, "total_tokens": 13},
                },
            )

        @staticmethod
        def models(_provider_id=None):
            return {"object": "list", "data": []}

    service = Service(str(tmp_path))
    key = service.store.create_key({"name": "Work"})["key"]
    app = FastAPI()
    register_public_gateway_routes(app, service)
    client = TestClient(app)
    body = {"model": "public/test"}
    assert client.post("/v1/responses", json=body, headers={"x-api-key": "wrong"}).status_code == 401
    for headers in ({"x-api-key": key}, {"Authorization": f"Bearer {key}"}):
        assert client.post("/v1/responses", json=body, headers=headers).status_code == 200
    today = datetime.now().astimezone().date().isoformat()
    stats = PublicGatewayUsageStore(str(tmp_path)).aggregate(today)

    assert stats["totals"]["totalTokens"] == 26
    assert stats["groups"][0]["keyName"] == "Work"
    assert stats["groups"][0]["models"][0]["modelId"] == "public/test"
    groups = PublicGatewayUsageStore(str(tmp_path)).aggregate(today, "provider_account")["groups"]
    assert [(group["id"], group["totalTokens"]) for group in groups] == [("account:openai:sample-account", 26)]
    assert key not in (tmp_path / ".runtime" / "public-gateway-usage" / f"{today}.jsonl").read_text()


def test_history_without_key_metadata_remains_in_totals(tmp_path):
    store = PublicGatewayUsageStore(str(tmp_path))
    today = datetime.now().astimezone().date().isoformat()
    root = tmp_path / ".runtime" / "public-gateway-usage"
    root.mkdir(parents=True)
    (root / f"{today}.jsonl").write_text(json.dumps({
        "date": today, "requestId": "old", "clientIp": "10.0.0.2",
        "modelId": "public/test", "usage": {"total_tokens": 13},
    }) + "\n", encoding="utf-8")
    store.record_completed(
        request_id="new", client_ip="10.0.0.2", model_id="public/test",
        protocol="responses", usage={"total_tokens": 7},
    )
    stats = store.aggregate(today)
    assert stats["totals"]["totalTokens"] == 20
    assert [(entry["kind"], entry["totalTokens"]) for entry in stats["groups"]] == [
        ("legacy", 13), ("no_key", 7),
    ]


def test_public_stream_records_usage_only_after_normal_completion(tmp_path):
    class Service:
        workspace_root = str(tmp_path)

        @staticmethod
        def authorize(_authorization, _x_api_key):
            return GatewayAuthorization(True, "Streaming client")

        @staticmethod
        def route_metadata(_protocol, _model_id):
            return {
                "providerId": "test-provider",
                "accountId": None,
                "upstreamModel": "upstream-model",
                "providerType": "openai",
                "authMode": "api_key",
            }

        @staticmethod
        def dispatch(_protocol, _payload, *, provider_id=None, on_route=None):
            if on_route:
                on_route(Service.route_metadata(_protocol, _payload['model']))
            return GatewayDispatchResult(
                status=200,
                content_type="text/event-stream",
                stream=iter(
                    [
                        b'event: response.completed\ndata: {"type":"response.completed","response":',
                        b'{"usage":{"input_tokens":6,"output_tokens":2,"total_tokens":8}}}\n\n',
                    ]
                ),
            )

        @staticmethod
        def models(_provider_id=None):
            return {"object": "list", "data": []}

    app = FastAPI()
    register_public_gateway_routes(app, Service())

    response = TestClient(app).post(
        "/v1/responses",
        json={"model": "public/stream", "stream": True},
    )
    today = datetime.now().astimezone().date().isoformat()
    stats = PublicGatewayUsageStore(str(tmp_path)).aggregate(today)

    assert response.status_code == 200
    assert stats["totals"]["totalTokens"] == 8
    assert stats["groups"][0]["keyName"] == "Streaming client"
    assert stats["groups"][0]["models"][0]["modelId"] == "public/stream"


def test_usage_store_rejects_non_iso_date(tmp_path):
    store = PublicGatewayUsageStore(str(tmp_path))

    try:
        store.aggregate("2026/08/26")
    except ValueError as exc:
        assert str(exc) == "Gateway usage date must use YYYY-MM-DD format."
    else:
        raise AssertionError("Expected invalid date to be rejected.")


def test_monthly_billing_compares_accounts_and_preserves_unattributed_usage(tmp_path, monkeypatch):
    monkeypatch.setattr("src.public_gateway.billing.list_accounts", lambda provider: [{"id": "one", "alias": "Work"}])
    store = PublicGatewayUsageStore(str(tmp_path))

    def record(request, day, account, tokens, *, key_id=None, key_name=None, month=2, model="public/a"):
        store.record_completed(
            request_id=request, client_ip="127.0.0.1", model_id=model, protocol="responses",
            usage={"total_tokens": tokens} if tokens is not None else {}, account_provider="openai",
            account_id=account, key_id=key_id, key_name=key_name, recorded_at=datetime(2024, month, day, 12),
        )

    record("first", 1, "one", 10, key_id="same", key_name="Original")
    record("first", 1, "one", 10, key_id="same", key_name="Original")
    record("second", 1, "two", 20, key_id="distinct", key_name="Renamed")
    record("third", 29, "one", 30, key_id="same", key_name="Renamed")
    record("other-model", 29, "one", 6, key_id="same", key_name="Renamed", model="public/b")
    record("fourth", 29, None, 5)
    record("missing", 29, "two", None)
    record("next-month", 1, "one", 900, month=3)

    report = monthly_billing(store, "2024-02", "provider_account")
    assert report["totals"]["totalTokens"] == 71
    assert report["totals"]["requestCount"] == 6
    assert report["totals"]["missingUsageRequestCount"] == 1
    assert [(account["id"], account["totalTokens"]) for account in report["accounts"]] == [
        ("account:openai:one", 46), ("account:openai:two", 20), ("unattributed", 5),
    ]
    assert report["accounts"][0]["accountAlias"] == "Work"
    assert report["days"][0]["accounts"]["account:openai:one"]["totalTokens"] == 10
    assert report["days"][0]["accounts"]["account:openai:two"]["totalTokens"] == 20
    assert report["days"][1]["accounts"] == {}
    assert report["days"][-1]["accounts"]["account:openai:one"]["totalTokens"] == 36
    assert store.aggregate("2024-02-29", "provider_account")["groups"][0]["models"][0]["totalTokens"] == 30
    assert [(row["modelId"], row["totalTokens"]) for row in report["records"]
            if row["date"] == "2024-02-29" and row["accountId"] == "account:openai:one"] == [
        ("public/a", 30), ("public/b", 6),
    ]
    assert sum(row["totalTokens"] for row in report["records"]) == report["totals"]["totalTokens"]
    assert sum(row["missingUsageRequestCount"] for row in report["records"]) == 1

    keys = monthly_billing(store, "2024-02", "gateway_key")["accounts"]
    assert [(key["id"], key["keyName"], key["totalTokens"]) for key in keys[:2]] == [
        ("key:same", "Renamed", 46), ("key:distinct", "Renamed", 20),
    ]

    device_report = monthly_billing(store, "2024-02", "device", device=BillingDevice("workstation", "工作室电脑"))
    device, = device_report["accounts"]
    assert (device["id"], device["deviceName"], device["totalTokens"]) == ("device:workstation", "工作室电脑", 71)
    assert {row["accountId"] for row in device_report["records"]} == {"device:workstation"}
    assert device_report["totals"] == report["totals"]


def test_account_device_billing_keeps_external_addresses_and_workspace_usage_separate(tmp_path, monkeypatch):
    from datetime import date

    from src.public_gateway.billing_devices import combine_device_billing, load_device_billing

    monkeypatch.setattr("src.public_gateway.billing.list_accounts", lambda provider: [{"id": "shared", "alias": "GPT Official"}])
    store = PublicGatewayUsageStore(str(tmp_path))
    for index, (source, address, account, tokens) in enumerate([
        ("agent_node", "10.0.0.10", "shared", 11),
        ("public_gateway", "::ffff:127.0.0.1", "shared", 12),
        ("public_gateway", "::ffff:192.168.1.10", "shared", 13),
        ("public_gateway", "192.168.1.10", "shared", 14),
        ("public_gateway", "192.168.1.20", "shared", 15),
        ("public_gateway", "", "shared", 17),
        ("public_gateway", "192.168.1.10", "other", 19),
    ]):
        store.record_completed(
            request_id=str(index), client_ip=address, model_id="gpt", protocol="responses", source=source,
            usage={"total_tokens": tokens}, account_provider="openai", account_id=account,
            recorded_at=datetime(2024, 2, 29, 12),
        )
    snapshot = load_device_billing(store, "2024-02")
    report = combine_device_billing(date(2024, 2, 1), [(BillingDevice("workspace", "主机"), snapshot)], [])
    assert len(report["days"]) == 29
    assert next(account for account in report["providerAccounts"] if account["accountId"] == "shared")["accountAlias"] == "GPT Official"
    subjects = {account["id"]: (account["kind"], account["clientAddress"]) for account in report["accounts"]}
    shared = {subjects[row["accountId"]]: row["totalTokens"] for row in report["records"]
              if row["providerAccountId"] == "account:openai:shared"}
    assert shared == {("device", None): 23, ("gateway_client", "192.168.1.10"): 27,
                      ("gateway_client", "192.168.1.20"): 15, ("unknown_client", None): 17}
    assert report["records"][0]["date"] == "2024-02-29"
    assert sum(row["totalTokens"] for row in report["records"]) == store.aggregate("2024-02-29")["totals"]["totalTokens"]


def test_task_billing_groups_multiple_requests_using_the_recorded_task_identity(tmp_path):
    from src.public_gateway.billing import daily_billing_records

    store = PublicGatewayUsageStore(str(tmp_path))
    for request, source, task, model, tokens in [
        ("agent:trace-one:1", "agent_node", None, "gpt", 15),
        ("agent:trace-one:1", "agent_node", None, "gpt", 15),
        ("agent:trace-one:context:2", "agent_node", None, "context", 10),
        ("agent:trace-one:3", "agent_node", "trace-one", "gpt", 20),
        ("agent:trace-two:1", "agent_node", "trace-two", "gpt", 12),
        ("req-gateway", "public_gateway", None, "gpt", 4),
    ]:
        store.record_completed(request_id=request, client_ip="127.0.0.1", model_id=model, protocol="responses",
                               source=source, task_id=task, usage={"total_tokens": tokens}, recorded_at=datetime(2024, 2, 29, 12))
    stats = store.aggregate("2024-02-29", "provider_account", by_task=True)
    assert stats["totals"] == store.aggregate("2024-02-29", "provider_account")["totals"]
    records = daily_billing_records(stats)
    assert {(row["taskId"], row["modelId"]): row["totalTokens"] for row in records} == {
        ("agent:trace-one", "gpt"): 35, ("agent:trace-one", "context"): 10,
        ("agent:trace-two", "gpt"): 12, ("gateway:req-gateway", "gpt"): 4,
    }
