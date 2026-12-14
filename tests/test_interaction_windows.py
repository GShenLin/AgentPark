import json
from threading import Event
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.user_interaction_schema import normalize_interaction_schema
from src.user_interaction_store import create_interaction_request, read_interaction_request, close_pending_interaction
from src.web_backend.graph_event_stream import GraphEventStreamStore
from src.web_backend.interaction_windows import InteractionWindows
from src.web_backend.user_interaction_api import UserInteractionApiDomain
from tests.test_node_window_alerts import wait_for


def pending():
    return create_interaction_request(schema=normalize_interaction_schema(title="Input"), timeout_sec=30,
        agent=SimpleNamespace(config={"graph_id": "g", "node_id": "n"}))


def created(request):
    return {"event": "runtime_notice", "source": "user_interaction", "stage": "user_interaction_created",
            "message": json.dumps({"request_id": request["id"]})}


def interaction_app(service):
    def log_event(graph_id, event, **fields):
        service.events.publish(graph_id, {"event": event, **fields})

    core = SimpleNamespace(
        node_windows=SimpleNamespace(interactions=service),
        node_ops=SimpleNamespace(require_node_visible=lambda *_: None),
        graph_runtime=SimpleNamespace(_log_graph_event=log_event),
        default_graph_id="g",
    )
    api = UserInteractionApiDomain(core)
    app = FastAPI()
    app.get("/api/user-interactions")(api.list_user_interactions)
    app.get("/api/user-interactions/{request_id}")(api.get_user_interaction)
    app.post("/api/user-interactions/{request_id}/submit")(api.submit_user_interaction)
    return app


def web_request_ids(client):
    response = client.get("/api/user-interactions?status=pending&web_only=true")
    assert response.status_code == 200
    return [item["id"] for item in response.json()["requests"]]


def test_backend_opens_request_once_without_any_browser_connection():
    events, calls = GraphEventStreamStore(), []
    service = InteractionWindows(events, lambda *args: calls.append(args))
    request = pending()
    service.start(8788)
    try:
        events.publish("g", created(request))
        events.publish("g", created(request))
        wait_for(lambda: events.get("g").get("event") == "user_interaction_delivery")
        assert read_interaction_request(request["id"])["desktop"]["status"] == "opened"
        assert calls == [(request["id"], 8788)]
        assert events.get("g")["desktop_status"] == "opened"
    finally:
        service.close()


def test_closed_and_snapshot_requests_never_launch():
    events, calls = GraphEventStreamStore(), []
    service = InteractionWindows(events, lambda *args: calls.append(args))
    request = pending()
    close_pending_interaction(request["id"], "Stopped")
    service.start(8788)
    try:
        events.publish("g", created(request))
        events.publish("g", {**created(pending()), "stream_snapshot": True})
    finally:
        service.close()
    assert not calls


def test_failed_widget_is_visible_in_request_and_later_requests_still_deliver():
    events = GraphEventStreamStore()
    def fail(*_args):
        raise RuntimeError("Electron missing")
    service = InteractionWindows(events, fail)
    client = TestClient(interaction_app(service), client=("127.0.0.1", 12345))
    first, second = pending(), pending()
    service.start(8788)
    try:
        events.publish("g", created(first))
        wait_for(lambda: read_interaction_request(first["id"]).get("desktop", {}).get("status") == "failed")
        assert read_interaction_request(first["id"])["desktop"]["error"] == "Electron missing"
        assert web_request_ids(client) == [first["id"]]
        service.launch = lambda *_: {"ok": True}
        events.publish("g", created(second))
        wait_for(lambda: read_interaction_request(second["id"]).get("desktop", {}).get("status") == "opened")
        assert web_request_ids(client) == [first["id"]]
    finally:
        service.close()


def test_local_web_never_renders_desktop_requests_before_during_or_after_launch():
    events = GraphEventStreamStore()
    launching, release = Event(), Event()

    def launch(_request_id, _port):
        launching.set()
        assert release.wait(5)
        return {"ok": True}

    service = InteractionWindows(events, launch)
    app = interaction_app(service)
    local = TestClient(app, client=("127.0.0.1", 12345))
    remote = TestClient(app, client=("192.168.1.10", 12345))
    service.start(8788)
    try:
        first = pending()
        request_id = first["id"]
        assert web_request_ids(local) == []  # A list read can beat the launch worker.
        events.publish("g", created(first))
        assert launching.wait(3)
        assert read_interaction_request(request_id)["desktop"]["status"] == "opening"
        assert web_request_ids(local) == []
        release.set()
        wait_for(lambda: read_interaction_request(request_id)["desktop"]["status"] == "opened")
        assert web_request_ids(local) == []
        assert web_request_ids(remote) == [request_id]

        # The independent window still reads and submits its request by ID.
        target = f"/api/user-interactions/{request_id}"
        assert local.get(target).json()["request"]["status"] == "pending"
        submitted = local.post(f"{target}/submit", json={"response": {"values": {"message": "Done"}}})
        assert submitted.status_code == 200, submitted.text
        assert submitted.json()["request"]["status"] == "submitted"

        second = pending()
        events.publish("g", created(second))
        wait_for(lambda: read_interaction_request(second["id"]).get("desktop", {}).get("status") == "opened")
        assert web_request_ids(local) == []
        assert web_request_ids(remote) == [second["id"]]
    finally:
        release.set()
        service.close()


def test_local_web_remains_available_without_a_running_desktop_service():
    service = InteractionWindows(GraphEventStreamStore(), lambda *_: None)
    local = TestClient(interaction_app(service), client=("127.0.0.1", 12345))
    request = pending()
    assert web_request_ids(local) == [request["id"]]
