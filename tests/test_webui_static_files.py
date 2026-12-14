from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from src.web_backend.webui_static_files import WebUiStaticFiles


@pytest.fixture
def ui(tmp_path):
    (tmp_path / "index.html").write_text('<script src="/assets/new-build.js"></script>', encoding="utf-8")
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets/new-build.js").write_text('console.log("new build")', encoding="utf-8")
    app = FastAPI()
    app.mount("/", WebUiStaticFiles(directory=tmp_path, html=True))
    return TestClient(app), tmp_path


@pytest.mark.parametrize("url", ["/", "/index.html", "/?node-window=1"])
def test_entry_documents_are_not_stored_in_browser_or_electron_cache(ui, url):
    client, _ = ui
    response = client.get(url)
    assert response.status_code == 200
    assert response.headers['cache-control'] == 'no-store'
    cached = client.get(url, headers={'If-None-Match': response.headers['etag']})
    assert cached.status_code == 304
    assert cached.headers['cache-control'] == 'no-store'


def test_new_build_is_returned_when_client_revalidates_old_html(ui):
    client, root = ui
    previous = client.get('/')
    (root / 'index.html').write_text('<script src="/assets/replacement-build.js"></script>', encoding='utf-8')
    response = client.get('/', headers={'If-None-Match': previous.headers['etag']})
    assert response.status_code == 200
    assert 'replacement-build.js' in response.text
    assert response.headers['cache-control'] == 'no-store'


def test_assets_keep_normal_conditional_caching(ui):
    client, _ = ui
    response = client.get('/assets/new-build.js')
    assert response.status_code == 200
    assert response.headers.get('cache-control') != 'no-store'
    assert client.get('/assets/new-build.js', headers={'If-None-Match': response.headers['etag']}).status_code == 304
