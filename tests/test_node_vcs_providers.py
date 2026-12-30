"""Tests for multi-VCS detection, SVN service, Perforce service, and P4 config persistence."""
from __future__ import annotations

import json
from pathlib import Path

from src.workspace_git.contracts import PerforceConnectionConfig
from src.workspace_git.perforce_parser import (
    client_file_to_rel_path,
    normalize_p4_unified_diff,
    parse_ztag_records,
)
from src.workspace_git.vcs_detect import VcsCommandOutput, detect_available_vcs
from tests.test_node_message_queue import queue_app


BASE_URL = "/api/nodes/instances/node/git"


def _configure(path: str | Path, **values) -> None:
    config = json.loads(Path(path).read_text(encoding="utf-8"))
    Path(path).write_text(json.dumps({**config, **values}), encoding="utf-8")


def test_vcs_detection_finds_git_svn_and_perforce_markers(tmp_path):
    ws = tmp_path / "multi"
    ws.mkdir()
    assert detect_available_vcs(ws) == []

    (ws / ".git").mkdir()
    (ws / ".svn").mkdir()
    (ws / ".p4config").write_text("P4PORT=localhost:1666\n", encoding="utf-8")
    assert detect_available_vcs(ws) == ["git", "svn", "perforce"]

    p4_only = tmp_path / "p4-only"
    p4_only.mkdir()
    assert detect_available_vcs(p4_only, PerforceConnectionConfig(p4port="ssl:p4:1666", p4client="my_ws")) == [
        "perforce"
    ]


def test_perforce_parser_helpers():
    raw_ztag = (
        "... clientName my_client\n"
        "... clientRoot E:\\Work\\Game\n"
        "... desc First line\n"
        "Second line\n\n"
        "... change 42\n"
        "... user alice\n"
    )
    records = parse_ztag_records(raw_ztag)
    assert len(records) == 2
    assert records[0]["clientName"] == "my_client"
    assert records[0]["desc"] == "First line\nSecond line"
    assert records[1]["change"] == "42"

    assert client_file_to_rel_path("//my_client/Source/Foo.cpp", "my_client") == "Source/Foo.cpp"

    p4_diff = "==== //depot/main/Source/Foo.cpp#3 - E:\\Work\\Game\\Source\\Foo.cpp ====\n@@ -1,1 +1,1 @@\n-old\n+new\n"
    normalized = normalize_p4_unified_diff(p4_diff, "Source/Foo.cpp")
    assert normalized.startswith("--- a/Source/Foo.cpp\n+++ b/Source/Foo.cpp\n@@ -1,1 +1,1 @@")


def test_svn_api_status_diff_history_commit_detail_and_actions(queue_app, tmp_path, monkeypatch):
    import src.workspace_git.svn_service as svn_mod

    client, _, path = queue_app
    ws = tmp_path / "svn-wc"
    ws.mkdir()
    (ws / ".svn").mkdir()
    (ws / "foo.txt").write_text("line1\nline2\n", encoding="utf-8")
    _configure(path, working_path=str(ws))

    calls: list[list[str]] = []

    def fake_run(exe, cwd, args, **kwargs):
        assert exe == "svn"
        calls.append(args)
        if args[:2] == ["info", "--xml"]:
            xml = (
                f'<?xml version="1.0"?><info><entry path="." revision="12">'
                f"<url>https://svn.example.com/repo/trunk</url>"
                f"<relative-url>^/trunk</relative-url>"
                f"<repository><root>https://svn.example.com/repo</root></repository>"
                f"<wc-info><wcroot-abspath>{ws}</wcroot-abspath></wc-info>"
                f"</entry></info>"
            )
            return VcsCommandOutput(0, xml, "")
        if args[:2] == ["status", "--xml"]:
            xml = (
                '<?xml version="1.0"?><status><target path=".">'
                '<entry path="foo.txt"><wc-status item="modified" props="none"/></entry>'
                '<entry path="new.txt"><wc-status item="unversioned" props="none"/></entry>'
                "</target></status>"
            )
            return VcsCommandOutput(0, xml, "")
        if args[0] == "diff" and "-c" not in args:
            return VcsCommandOutput(0, "--- foo.txt\n+++ foo.txt\n@@ -1,1 +1,1 @@\n-old\n+new\n", "")
        if args[:2] == ["diff", "-c"]:
            return VcsCommandOutput(0, "--- foo.txt\n+++ foo.txt\n@@ -1,1 +1,1 @@\n-v1\n+v2\n", "")
        if args[:3] == ["log", "--xml", "-v"]:
            xml = (
                '<?xml version="1.0"?><log><logentry revision="12">'
                "<author>alice</author><date>2026-12-29T10:00:00.000000Z</date>"
                "<paths><path kind=\"file\" action=\"M\">/trunk/foo.txt</path></paths>"
                "<msg>Fix widget\n\nBody details</msg></logentry></log>"
            )
            return VcsCommandOutput(0, xml, "")
        if args[:2] == ["log", "--xml"]:
            xml = (
                '<?xml version="1.0"?><log>'
                '<logentry revision="12"><author>alice</author><date>2026-12-29T10:00:00.000000Z</date><msg>Fix widget</msg></logentry>'
                '<logentry revision="11"><author>bob</author><date>2026-12-28T10:00:00.000000Z</date><msg>Init</msg></logentry>'
                "</log>"
            )
            return VcsCommandOutput(0, xml, "")
        if args[0] in {"add", "revert", "commit", "update"}:
            return VcsCommandOutput(0, "ok\n", "")
        raise AssertionError(f"Unexpected svn args: {args}")

    monkeypatch.setattr(svn_mod, "_svn_available", lambda: True)
    monkeypatch.setattr(svn_mod, "run_vcs_command", fake_run)

    # Auto-detect picks SVN for a .svn workspace
    status_res = client.get(f"{BASE_URL}/status", params={"graph_id": "work"})
    assert status_res.status_code == 200, status_res.text
    status = status_res.json()
    assert status["vcs"] == "svn"
    assert status["available_vcs"] == ["svn"]
    assert status["is_repo"] is True
    assert status["branch"] == "trunk"
    assert status["remote_name"] == "r12"
    by_path = {entry["path"]: entry for entry in status["entries"]}
    assert by_path["foo.txt"]["staged"] is True
    assert by_path["new.txt"]["untracked"] is True

    # Diff, history, commit detail, commit diff
    diff_res = client.get(f"{BASE_URL}/diff", params={"graph_id": "work", "vcs": "svn", "path": "foo.txt", "scope": "staged"})
    assert diff_res.status_code == 200
    assert "+new" in diff_res.json()["patch"]

    hist_res = client.get(f"{BASE_URL}/history", params={"graph_id": "work", "vcs": "svn"})
    assert hist_res.status_code == 200
    commits = hist_res.json()["commits"]
    assert [c["hash"] for c in commits] == ["r12", "r11"]
    assert commits[0]["parents"] == ["r11"]
    assert commits[0]["is_head"] is True

    detail_res = client.get(f"{BASE_URL}/commit", params={"graph_id": "work", "vcs": "svn", "commit": "r12"})
    assert detail_res.status_code == 200
    assert detail_res.json()["files"] == [{"path": "foo.txt", "original_path": None, "status": "M"}]

    cdiff_res = client.get(
        f"{BASE_URL}/commit-diff",
        params={"graph_id": "work", "vcs": "svn", "commit": "r12", "path": "foo.txt"},
    )
    assert cdiff_res.status_code == 200
    assert "+v2" in cdiff_res.json()["patch"]

    # Actions: add, update, commit
    assert (
        client.post(
            f"{BASE_URL}/action",
            params={"graph_id": "work", "vcs": "svn"},
            json={"action": "stage", "vcs": "svn", "paths": ["new.txt"]},
        ).status_code
        == 200
    )
    assert (
        client.post(
            f"{BASE_URL}/action",
            params={"graph_id": "work", "vcs": "svn"},
            json={"action": "pull", "vcs": "svn"},
        ).status_code
        == 200
    )
    assert (
        client.post(
            f"{BASE_URL}/action",
            params={"graph_id": "work", "vcs": "svn"},
            json={"action": "commit", "vcs": "svn", "message": "submit changes"},
        ).status_code
        == 200
    )


def test_perforce_api_p4_config_persistence_and_operations(queue_app, tmp_path, monkeypatch):
    import src.workspace_git.perforce_service as p4_mod

    client, _, path = queue_app
    ws = tmp_path / "p4-ws"
    ws.mkdir()
    (ws / "Actor.cpp").write_text("int a = 1;\n", encoding="utf-8")
    _configure(path, working_path=str(ws))

    seen_args: list[list[str]] = []

    def fake_run(exe, cwd, args, **kwargs):
        assert exe == "p4"
        seen_args.append(args)
        if "info" in args:
            return VcsCommandOutput(
                0,
                f"... clientName my_ue_ws\n... clientRoot {ws}\n... clientStream //depot/main\n... serverAddress ssl:p4.local:1666\n",
                "",
            )
        if "opened" in args:
            return VcsCommandOutput(
                0,
                "... depotFile //depot/main/Actor.cpp\n... clientFile //my_ue_ws/Actor.cpp\n... action edit\n",
                "",
            )
        if "diff" in args:
            return VcsCommandOutput(
                0,
                f"==== //depot/main/Actor.cpp#4 - {ws / 'Actor.cpp'} ====\n@@ -1,1 +1,1 @@\n-int a = 0;\n+int a = 1;\n",
                "",
            )
        if "changes" in args:
            return VcsCommandOutput(
                0,
                "... change 501\n... user dev\n... time 1767000000\n... desc Fix actor tick\n\n"
                "... change 500\n... user dev\n... time 1766900000\n... desc Initial\n",
                "",
            )
        if "describe" in args and "-s" in args:
            return VcsCommandOutput(
                0,
                "... change 501\n... user dev\n... time 1767000000\n... desc Fix actor tick\nDetails\n"
                "... depotFile0 //depot/main/Actor.cpp\n... action0 edit\n",
                "",
            )
        if "where" in args:
            return VcsCommandOutput(0, f"... path {ws / 'Actor.cpp'}\n", "")
        if "describe" in args and "-du" in args:
            return VcsCommandOutput(
                0,
                "==== //depot/main/Actor.cpp#4 (text) ====\n@@ -1,1 +1,1 @@\n-old\n+new\n",
                "",
            )
        if any(cmd in args for cmd in ("sync", "submit", "revert", "reconcile", "edit")):
            return VcsCommandOutput(0, "ok\n", "")
        raise AssertionError(f"Unexpected p4 args: {args}")

    monkeypatch.setattr(p4_mod, "_p4_available", lambda: True)
    monkeypatch.setattr(p4_mod, "run_vcs_command", fake_run)

    # Save P4 connection settings onto node config
    cfg_res = client.post(
        f"{BASE_URL}/action",
        params={"graph_id": "work", "vcs": "perforce"},
        json={
            "action": "set_p4_config",
            "vcs": "perforce",
            "p4_config": {"p4port": "ssl:p4.local:1666", "p4user": "dev", "p4client": "my_ue_ws"},
        },
    )
    assert cfg_res.status_code == 200, cfg_res.text
    cfg_status = cfg_res.json()["status"]
    assert cfg_status["vcs"] == "perforce"
    assert cfg_status["is_repo"] is True
    assert cfg_status["branch"] == "//depot/main"
    assert cfg_status["entries"][0]["path"] == "Actor.cpp"
    assert cfg_status["p4_config"] == {"p4port": "ssl:p4.local:1666", "p4user": "dev", "p4client": "my_ue_ws"}

    # Verify saved P4 config flags were passed to p4 CLI
    assert ["-p", "ssl:p4.local:1666", "-u", "dev", "-c", "my_ue_ws", "-ztag", "info"] in seen_args

    # History, changelist detail, changelist diff, sync & submit
    hist_res = client.get(f"{BASE_URL}/history", params={"graph_id": "work", "vcs": "perforce"})
    assert hist_res.status_code == 200
    assert [c["hash"] for c in hist_res.json()["commits"]] == ["@501", "@500"]

    detail_res = client.get(f"{BASE_URL}/commit", params={"graph_id": "work", "vcs": "perforce", "commit": "@501"})
    assert detail_res.status_code == 200
    assert detail_res.json()["files"] == [
        {"path": "Actor.cpp", "original_path": "//depot/main/Actor.cpp", "status": "M"}
    ]

    cdiff_res = client.get(
        f"{BASE_URL}/commit-diff",
        params={
            "graph_id": "work",
            "vcs": "perforce",
            "commit": "@501",
            "path": "Actor.cpp",
            "original_path": "//depot/main/Actor.cpp",
        },
    )
    assert cdiff_res.status_code == 200
    assert "+new" in cdiff_res.json()["patch"]

    assert (
        client.post(
            f"{BASE_URL}/action",
            params={"graph_id": "work", "vcs": "perforce"},
            json={"action": "pull", "vcs": "perforce"},
        ).status_code
        == 200
    )
    assert (
        client.post(
            f"{BASE_URL}/action",
            params={"graph_id": "work", "vcs": "perforce"},
            json={"action": "commit", "vcs": "perforce", "message": "submit actor fix"},
        ).status_code
        == 200
    )


def test_svn_ignore_and_untrack_actions(queue_app, tmp_path, monkeypatch):
    import src.workspace_git.ignore as ignore_mod
    import src.workspace_git.svn_service as svn_mod

    client, _, path = queue_app
    ws = tmp_path / "svn-ignore-wc"
    ws.mkdir()
    (ws / ".svn").mkdir()
    (ws / "assets").mkdir()
    (ws / "assets" / "preview.png").write_bytes(b"png")
    (ws / "tracked.txt").write_text("hello\n", encoding="utf-8")
    _configure(path, working_path=str(ws))

    props: dict[tuple[str, str], str] = {}
    recorded: list[list[str]] = []

    def fake_run(exe, cwd, args, **kwargs):
        assert exe == "svn"
        recorded.append(args)
        if args[:2] == ["info", "--xml"]:
            xml = (
                f'<?xml version="1.0"?><info><entry path="." revision="5">'
                f"<url>https://svn.example.com/repo/trunk</url>"
                f"<relative-url>^/trunk</relative-url>"
                f"<repository><root>https://svn.example.com/repo</root></repository>"
                f"<wc-info><wcroot-abspath>{ws}</wcroot-abspath></wc-info>"
                f"</entry></info>"
            )
            return VcsCommandOutput(0, xml, "")
        if args[0] == "info":
            return VcsCommandOutput(0, "Path: assets\n", "")
        if args[:2] == ["status", "--xml"]:
            xml = (
                '<?xml version="1.0"?><status><target path=".">'
                '<entry path="tracked.txt"><wc-status item="modified" props="none"/></entry>'
                '<entry path="assets/preview.png"><wc-status item="unversioned" props="none"/></entry>'
                "</target></status>"
            )
            return VcsCommandOutput(0, xml, "")
        if args[0] == "propget":
            prop_name = args[1]
            target_dir = args[-1]
            return VcsCommandOutput(0, props.get((prop_name, target_dir), ""), "")
        if args[0] == "propset":
            prop_name = args[1]
            file_idx = args.index("-F") + 1
            target_dir = args[-1]
            props[(prop_name, target_dir)] = Path(args[file_idx]).read_text(encoding="utf-8")
            return VcsCommandOutput(0, f"property '{prop_name}' set on '{target_dir}'\n", "")
        if args[0] in {"delete", "revert"}:
            return VcsCommandOutput(0, "ok\n", "")
        raise AssertionError(f"Unexpected svn args: {args}")

    monkeypatch.setattr(svn_mod, "_svn_available", lambda: True)
    monkeypatch.setattr(svn_mod, "run_vcs_command", fake_run)
    monkeypatch.setattr(ignore_mod, "run_vcs_command", fake_run)

    # Ignore file writes basename into parent dir's svn:ignore
    r_file = client.post(
        f"{BASE_URL}/action",
        params={"graph_id": "work", "vcs": "svn"},
        json={"action": "ignore", "vcs": "svn", "path": "assets/preview.png", "ignore_target": "file"},
    )
    assert r_file.status_code == 200, r_file.text
    assert "preview.png" in props[("svn:ignore", "assets")].splitlines()

    # Ignore folder writes folder name into root svn:ignore
    r_dir = client.post(
        f"{BASE_URL}/action",
        params={"graph_id": "work", "vcs": "svn"},
        json={"action": "ignore", "vcs": "svn", "path": "assets", "ignore_target": "folder"},
    )
    assert r_dir.status_code == 200, r_dir.text
    assert "assets" in props[("svn:ignore", ".")].splitlines()

    # Ignore extension writes *.png into svn:global-ignores on working copy root
    r_ext = client.post(
        f"{BASE_URL}/action",
        params={"graph_id": "work", "vcs": "svn"},
        json={"action": "ignore", "vcs": "svn", "path": "assets/preview.png", "ignore_target": "extension"},
    )
    assert r_ext.status_code == 200, r_ext.text
    assert "*.png" in props[("svn:global-ignores", ".")].splitlines()

    # Untrack calls svn delete --keep-local
    r_untrack = client.post(
        f"{BASE_URL}/action",
        params={"graph_id": "work", "vcs": "svn"},
        json={"action": "untrack", "vcs": "svn", "path": "tracked.txt"},
    )
    assert r_untrack.status_code == 200, r_untrack.text
    assert any(cmd[:3] == ["delete", "--keep-local", "--non-interactive"] for cmd in recorded)


def test_perforce_ignore_and_untrack_actions(queue_app, tmp_path, monkeypatch):
    import src.workspace_git.ignore as ignore_mod
    import src.workspace_git.perforce_service as p4_mod

    client, _, path = queue_app
    ws = tmp_path / "p4-ignore-ws"
    ws.mkdir()
    (ws / "Saved" / "Logs").mkdir(parents=True)
    (ws / "Saved" / "Logs" / "game.log").write_text("log\n", encoding="utf-8")
    (ws / "Actor.cpp").write_text("int a = 1;\n", encoding="utf-8")
    _configure(path, working_path=str(ws))

    recorded: list[list[str]] = []

    def fake_run(exe, cwd, args, **kwargs):
        assert exe == "p4"
        recorded.append(args)
        if "info" in args:
            return VcsCommandOutput(
                0,
                f"... clientName my_ue_ws\n... clientRoot {ws}\n... clientStream //depot/main\n... serverAddress ssl:p4.local:1666\n",
                "",
            )
        if "opened" in args:
            return VcsCommandOutput(
                0,
                "... depotFile //depot/main/Actor.cpp\n... clientFile //my_ue_ws/Actor.cpp\n... action edit\n",
                "",
            )
        if any(cmd in args for cmd in ("revert", "delete")):
            return VcsCommandOutput(0, "ok\n", "")
        raise AssertionError(f"Unexpected p4 args: {args}")

    monkeypatch.setattr(p4_mod, "_p4_available", lambda: True)
    monkeypatch.setattr(p4_mod, "run_vcs_command", fake_run)
    monkeypatch.setattr(ignore_mod, "run_vcs_command", fake_run)
    monkeypatch.delenv("P4IGNORE", raising=False)

    # Ignore file, folder, and extension append anchored patterns to .p4ignore
    for payload in (
        {"action": "ignore", "vcs": "perforce", "path": "Saved/Logs/game.log", "ignore_target": "file"},
        {"action": "ignore", "vcs": "perforce", "path": "Saved", "ignore_target": "folder"},
        {"action": "ignore", "vcs": "perforce", "path": "Saved/Logs/game.log", "ignore_target": "extension"},
    ):
        res = client.post(f"{BASE_URL}/action", params={"graph_id": "work", "vcs": "perforce"}, json=payload)
        assert res.status_code == 200, res.text

    p4ignore_lines = (ws / ".p4ignore").read_text(encoding="utf-8").splitlines()
    assert "/Saved/Logs/game.log" in p4ignore_lines
    assert "/Saved/" in p4ignore_lines
    assert "*.log" in p4ignore_lines

    # Untrack on opened-for-edit file reverts with -k then deletes with -k (keeps local file)
    res_untrack = client.post(
        f"{BASE_URL}/action",
        params={"graph_id": "work", "vcs": "perforce"},
        json={"action": "untrack", "vcs": "perforce", "path": "Actor.cpp"},
    )
    assert res_untrack.status_code == 200, res_untrack.text
    assert any("revert" in cmd and "-k" in cmd for cmd in recorded)
    assert any("delete" in cmd and "-k" in cmd for cmd in recorded)

