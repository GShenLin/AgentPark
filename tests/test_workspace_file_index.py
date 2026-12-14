"""File discovery boundaries, refresh lifecycle, and indexed matching semantics."""
from pathlib import Path
import threading
import time

import pytest

from src.workspace_file_index import WorkspaceFileIndexes, scan
from src.workspace_file_search import FileIndex, FileSearchQuery


@pytest.fixture
def indexes():
    service = WorkspaceFileIndexes(refresh_seconds=3600)
    yield service
    service.close()


def ready(service, root, query=""):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        result = service.search(root, FileSearchQuery(query=query))
        if not result.indexing:
            assert not result.error
            return result
        time.sleep(0.005)
    pytest.fail("File index did not become ready")


def test_literal_filename_and_path_search_with_ranking():
    index = FileIndex.build(["src/Review.test.ts", "deep/review", "reviewer.py", "review/readme.md", "中文/报告.txt"])
    assert index.search("REVIEW", 4) == ("deep/review", "reviewer.py", "src/Review.test.ts", "review/readme.md")
    assert index.search(r"src\review", 30) == ("src/Review.test.ts",)
    assert index.search("报告", 30) == ("中文/报告.txt",)
    assert index.search(".test", 30) == ("src/Review.test.ts",)
    assert not index.search("r.*", 30)  # Literal, not a regex/glob.
    assert index.search("报", 1) == ("中文/报告.txt",)
    assert len(index.search("", 2)) == 2


def test_background_build_is_shared_and_queries_do_not_scan(indexes, tmp_path, monkeypatch):
    import src.workspace_file_index as module
    entered, release = threading.Event(), threading.Event()
    original_scan = module.scan
    calls = []

    def blocked(*args):
        calls.append(args[0])
        entered.set()
        assert release.wait(5)
        return original_scan(*args)

    monkeypatch.setattr(module, "scan", blocked)
    (tmp_path / "hello.txt").write_text("contents are never searched", encoding="utf-8")
    try:
        assert indexes.search(tmp_path, FileSearchQuery()).indexing
        assert entered.wait(2)
        for text in ("h", "he", "hel"):
            assert indexes.search(tmp_path, FileSearchQuery(query=text)).indexing
    finally:
        release.set()
    assert ready(indexes, tmp_path, "hello").files[0].path == str(tmp_path / "hello.txt")
    assert not ready(indexes, tmp_path, "contents").files
    assert len(calls) == 1


def test_incremental_refresh_reuses_unchanged_directories_and_tracks_renames(tmp_path, monkeypatch):
    import src.workspace_file_index as module
    tmp_path = tmp_path / "workspace"
    tmp_path.mkdir()
    nested = tmp_path / "src"
    nested.mkdir()
    (nested / "a.py").touch()
    first, paths, truncated = scan(tmp_path, {})
    assert paths == ["src/a.py"] and not truncated
    original = module.os.scandir
    calls = []

    def record(path):
        calls.append(Path(path))
        return original(path)

    monkeypatch.setattr(module.os, "scandir", record)
    same, _, _ = scan(tmp_path, first)
    assert same == first and not calls
    (nested / "a.py").rename(nested / "renamed.py")
    # Explicit timestamp avoids filesystem clock resolution assumptions.
    module.os.utime(nested, ns=(first["src"].modified + 1_000_000, first["src"].modified + 1_000_000))
    _, paths, _ = scan(tmp_path, first)
    assert paths == ["src/renamed.py"]
    assert calls == [nested]


def test_generated_directories_are_pruned_and_file_cap_is_explicit(tmp_path, monkeypatch):
    import src.workspace_file_index as module
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules/hidden.js").touch()
    for number in range(5):
        (tmp_path / f"{number}.txt").touch()
    monkeypatch.setattr(module, "MAX_FILES", 3)
    directories, paths, truncated = scan(tmp_path, {})
    assert len(paths) == 3 and truncated
    assert all("node_modules" not in path for path in paths)
    assert scan(tmp_path, directories)[2]  # A cached truncated directory stays truncated.


def test_unreadable_directory_reports_error_instead_of_empty_results(indexes, tmp_path, monkeypatch):
    import src.workspace_file_index as module

    def fail(*args):
        raise PermissionError("Cannot read private directory")

    monkeypatch.setattr(module, "scan", fail)
    indexes.search(tmp_path, FileSearchQuery())
    indexes.close()
    result = indexes.search(tmp_path, FileSearchQuery())
    assert "Cannot read" in result.error
    assert not result.indexing


def test_symlink_and_junction_trees_are_not_followed(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").touch()
    root = tmp_path / "workspace"
    root.mkdir()
    try:
        (root / "linked").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("Symlink creation is unavailable for this account")
    assert scan(root, {})[1] == []


def test_junction_reparse_points_are_pruned_without_stating_every_file(tmp_path, monkeypatch):
    import stat
    from types import SimpleNamespace
    import src.workspace_file_index as module

    root = tmp_path / "workspace"
    junction = root / "junction"
    junction.mkdir(parents=True)
    (junction / "secret.txt").touch()
    original = Path.lstat
    tag = 0xA0000003
    monkeypatch.setattr(module.stat, "IO_REPARSE_TAG_MOUNT_POINT", tag, raising=False)

    def fake_lstat(path):
        if path == junction:
            return SimpleNamespace(st_mode=stat.S_IFDIR, st_mtime_ns=0, st_reparse_tag=tag)
        return original(path)

    monkeypatch.setattr(Path, "lstat", fake_lstat)
    assert scan(root, {})[1] == []


def test_busy_roots_are_not_evicted_and_idle_cache_capacity_is_bounded(tmp_path, monkeypatch):
    import src.workspace_file_index as module
    entered, release = threading.Event(), threading.Event()
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir(); second.mkdir()
    original = module.scan

    def blocked(root, previous):
        entered.set()
        assert release.wait(5)
        return original(root, previous)

    monkeypatch.setattr(module, "scan", blocked)
    service = WorkspaceFileIndexes(capacity=1, refresh_seconds=3600)
    try:
        service.search(first, FileSearchQuery())
        assert entered.wait(2)
        with pytest.raises(RuntimeError, match="busy"):
            service.search(second, FileSearchQuery())
        release.set()
        ready(service, first)
        ready(service, second)
        assert list(service._roots) == [second.resolve()]
    finally:
        release.set()
        service.close()


def test_remote_operation_uses_the_same_index_and_strict_contract(indexes, tmp_path, monkeypatch):
    import src.workspace_file_index as module
    from src.remote_worker.protocol import RemoteTask
    from src.remote_workspace.operations import WorkspaceOperationRegistry
    from src.workspace_file_search import FileSearchResult

    monkeypatch.setattr(module, "workspace_file_indexes", indexes)
    (tmp_path / "remote.py").touch()
    ready(indexes, tmp_path)
    registry = WorkspaceOperationRegistry()
    assert "search_workspace_files" in registry.capabilities
    task = RemoteTask("search", "search_workspace_files", {"query": "remote"}, str(tmp_path), 5)
    result = FileSearchResult.model_validate_json(registry.execute(task))
    assert result.files[0].name == "remote.py"
    with pytest.raises(ValueError):
        registry.execute(RemoteTask("bad", task.tool_name, {"root": "elsewhere"}, str(tmp_path), 5))
