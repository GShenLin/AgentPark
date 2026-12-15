import json

from scripts import windows_build_cache as cache


def test_restart_reuses_only_matching_build_inputs_and_outputs(tmp_path, monkeypatch):
    paths = ["webui/src/App.vue", "webui/dist/index.html", "webui/node_modules/.package-lock.json",
             "webui/package-lock.json", "pyproject.toml", "scripts/windows_build_cache.py"]
    for name in paths:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"initial")
    (tmp_path / ".runtime").mkdir()
    monkeypatch.setattr(cache, "__file__", str(tmp_path / paths[-1]))
    monkeypatch.setenv("AGENTPARK_STARTUP_LOG", str(tmp_path / ".runtime/test.log"))
    monkeypatch.setattr(cache.shutil, "which", lambda _: cache.sys.executable)

    class Installed:
        metadata = {"Name": "agentpark", "Version": "0.1"}

        def read_text(self, _):
            return json.dumps({"url": tmp_path.as_uri()})

    monkeypatch.setattr(cache.metadata, "distribution", lambda _: Installed())
    monkeypatch.setattr(cache.metadata, "distributions", lambda: [Installed()])
    assert cache.main("check") == 10
    assert cache.main("begin") == cache.main("record") == cache.main("check") == 0
    (tmp_path / "config").mkdir()
    (tmp_path / "config/config.json").write_text('{"server":{"port":9000}}', encoding="utf-8")
    assert cache.main("check") == 0
    for name in paths[:-1]:
        path = tmp_path / name
        path.write_bytes(b"changed")
        assert cache.main("check") == 10
        assert cache.main("plan") == (11 if name in paths[:2] else 10)
        path.write_bytes(b"initial")
    assert cache.main("plan") == 0
    (tmp_path / paths[1]).unlink()
    assert cache.main("plan") == 11
    (tmp_path / paths[1]).write_bytes(b"initial")
    (tmp_path / ".runtime/windows-build.json").write_text("{", encoding="utf-8")
    assert cache.main("plan") == 10
    assert cache.main("begin") == 0
    (tmp_path / "webui/src/added.ts").touch()
    assert cache.main("record") == 0
    assert cache.main("check") == 10
