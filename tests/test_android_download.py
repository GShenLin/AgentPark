import json

from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.providers.curl_types import CurlResponse
from src.web_backend.android_download import ANDROID_DOWNLOAD_PATH, PUBLIC_RELEASE_ROOT, android_download


def test_android_share_uses_the_public_release_feed_with_strict_version_validation(monkeypatch):
    manifest = {"applicationId": "app.agentpark.mobile", "versionName": "1.2.3",
                "versionCode": 12, "sha256": "a" * 64, "size": 100}

    async def request(_transport, **options):
        assert options["url"] == PUBLIC_RELEASE_ROOT + "latest.json"
        assert options["method"] == "GET" and not options["follow_redirects"]
        return CurlResponse(json.dumps(manifest), 200)

    monkeypatch.setattr("src.web_backend.android_download.CurlHttpTransport.request_async", request)
    app = FastAPI()
    app.get(ANDROID_DOWNLOAD_PATH)(android_download)
    with TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 12345)) as client:
        response = client.get(ANDROID_DOWNLOAD_PATH).raise_for_status()
        assert response.json() == {"url": PUBLIC_RELEASE_ROOT + "AgentPark-1.2.3-debug.apk"}
        assert response.headers["cache-control"] == "no-store"
        manifest["versionName"] = "../personal-archive"
        assert client.get(ANDROID_DOWNLOAD_PATH).status_code == 502
    with TestClient(app, base_url="https://workspace.example") as client:
        assert client.get(ANDROID_DOWNLOAD_PATH).status_code == 403
