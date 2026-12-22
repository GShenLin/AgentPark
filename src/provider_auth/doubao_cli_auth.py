"""ByteDance Doubao CLI (@bytedance/doubao-cli) local account detection, login launcher, and sync."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from src.file_transaction import atomic_write_text
from src.harness.install_manager import managed_argv
from src.harness.node_runtime import NodeRuntime, find_node_runtime
from src.runtime_cancellation import CancellationRequested
from .store import StoredAccount, save_account

_AUTH_CANDIDATE_FILES = (
    "auth.json",
    "credentials.json",
    "session.json",
    "account.json",
    "cookies.json",
)


class DoubaoCliAuthError(RuntimeError):
    """Raised when Doubao CLI inspection, login, or local sync fails."""


def doubao_cli_runtime_binary() -> Path | None:
    if sys.platform == "win32":
        local_app_data = str(os.environ.get("LOCALAPPDATA") or "").strip()
        if not local_app_data:
            return None
        candidate = Path(local_app_data) / "doubao_cli" / "app" / "current" / "doubao.exe"
    elif sys.platform == "darwin":
        candidate = Path.home() / "Library" / "Application Support" / "doubao_cli" / "app" / "current" / "doubao"
    else:
        xdg = str(os.environ.get("XDG_DATA_HOME") or "").strip()
        base = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "share"
        candidate = base / "doubao_cli" / "app" / "current" / "doubao"
    return candidate if candidate.is_file() else None


def doubao_cli_command_argv(*, runtime: NodeRuntime | None = None) -> list[str] | None:
    managed = managed_argv("doubao_cli", runtime=runtime) if runtime is not None else managed_argv("doubao_cli")
    if managed is not None:
        return managed
    found = shutil.which("doubao")
    if found:
        return [found]
    runtime_bin = doubao_cli_runtime_binary()
    return [str(runtime_bin)] if runtime_bin is not None else None


def doubao_cli_executable() -> str | None:
    argv = doubao_cli_command_argv()
    return argv[-1] if argv else None


def doubao_cli_home_dir() -> Path:
    return (Path.home() / ".doubao").resolve()


def _find_local_auth_file(home: Path) -> Path | None:
    for name in _AUTH_CANDIDATE_FILES:
        candidate = home / name
        if candidate.is_file():
            return candidate
    return None


def _run_doubao_cli(args: list[str], *, timeout: float = 12.0) -> subprocess.CompletedProcess[str]:
    try:
        active_rt = find_node_runtime()
        argv = doubao_cli_command_argv(runtime=active_rt)
        env = os.environ.copy()
        if active_rt is not None:
            active_rt.configure_env(env)
    except CancellationRequested:
        raise
    except (OSError, ValueError, RuntimeError) as exc:
        raise DoubaoCliAuthError(str(exc)) from exc
    if not argv:
        raise DoubaoCliAuthError("未检测到本机豆包 CLI（doubao），请先运行 npm install -g @bytedance/doubao-cli 安装。")
    kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
        "env": env,
        "stdin": subprocess.DEVNULL,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    try:
        return subprocess.run([*argv, *args], **kwargs)
    except (OSError, subprocess.SubprocessError) as exc:
        raise DoubaoCliAuthError(f"执行豆包 CLI 失败: {exc}") from exc


def _parse_status_output(stdout: str, stderr: str, returncode: int) -> dict[str, Any]:
    combined = f"{stdout}\n{stderr}".strip()
    parsed_json: dict[str, Any] | None = None
    for chunk in (stdout.strip(), stderr.strip()):
        if chunk.startswith("{") and chunk.endswith("}"):
            try:
                value = json.loads(chunk)
                if isinstance(value, dict):
                    parsed_json = value
                    break
            except json.JSONDecodeError:
                pass
    if parsed_json is not None:
        logged_in = bool(
            parsed_json.get("logged_in")
            or parsed_json.get("loggedIn")
            or parsed_json.get("authenticated")
            or (returncode == 0 and str(parsed_json.get("status") or "").lower() in {"ok", "authenticated", "logged_in"})
        )
        account = str(
            parsed_json.get("nickname")
            or parsed_json.get("name")
            or parsed_json.get("phone")
            or parsed_json.get("email")
            or parsed_json.get("user_id")
            or parsed_json.get("uid")
            or parsed_json.get("account")
            or ""
        ).strip()
        return {
            "logged_in": logged_in,
            "account": account or ("豆包 CLI 已登录" if logged_in else None),
            "uid": str(parsed_json.get("user_id") or parsed_json.get("uid") or "").strip(),
            "error": None if logged_in or returncode in {0, 4} else str(parsed_json.get("message") or parsed_json.get("error") or ""),
        }

    lowered = combined.lower()
    if returncode == 0 and "login_required" not in lowered and "未登录" not in combined:
        account_line = ""
        for line in combined.splitlines():
            clean = line.strip()
            if clean and not clean.startswith("{"):
                account_line = clean[:80]
                break
        return {
            "logged_in": True,
            "account": account_line or "豆包 CLI 已登录",
            "uid": "",
            "error": None,
        }
    if returncode == 4 or "login_required" in lowered or "未登录" in combined:
        return {"logged_in": False, "account": None, "uid": "", "error": None}
    return {
        "logged_in": False,
        "account": None,
        "uid": "",
        "error": combined[:300] or f"doubao auth status 退出码 {returncode}",
    }


def read_doubao_cli_local_account() -> dict[str, Any]:
    checked = int(time.time())
    executable: str | None = None
    error: str | None = None
    try:
        executable = doubao_cli_executable()
    except CancellationRequested:
        raise
    except (OSError, ValueError, RuntimeError) as exc:
        error = str(exc)
    installed = executable is not None
    home = doubao_cli_home_dir()
    auth_file = _find_local_auth_file(home)
    details: list[dict[str, str]] = []
    logged_in = False
    account: str | None = None
    auth_mode: str | None = None

    if installed:
        try:
            proc = _run_doubao_cli(["auth", "status"], timeout=8.0)
            parsed = _parse_status_output(proc.stdout, proc.stderr, proc.returncode)
            logged_in = bool(parsed["logged_in"])
            account = parsed["account"]
            error = parsed["error"] or None
            if logged_in:
                auth_mode = "doubao_account"
            if parsed["uid"]:
                details.append({"label": "用户 ID", "value": parsed["uid"]})
        except DoubaoCliAuthError as exc:
            error = str(exc)
    elif auth_file is not None:
        try:
            data = json.loads(auth_file.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data:
                logged_in = True
                auth_mode = "doubao_account"
                account = str(
                    data.get("nickname")
                    or data.get("name")
                    or data.get("phone")
                    or data.get("email")
                    or data.get("user_id")
                    or "豆包 CLI 已登录"
                ).strip()
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            error = f"无法读取 {auth_file.name}：{exc}"

    if executable:
        details.append({"label": "可执行文件", "value": executable})
    if login_manager.running:
        details.append({"label": "登录进程", "value": "正在等待本机终端完成登录…"})
    if login_manager.last_error and not error:
        error = login_manager.last_error

    return {
        "id": "doubao_cli",
        "label": "豆包 CLI",
        "cliInstalled": installed,
        "loggedIn": logged_in,
        "account": account,
        "plan": None,
        "authMode": auth_mode,
        "expiresAt": None,
        "expired": False,
        "sourcePath": str(auth_file or home),
        "details": details,
        "error": error,
        "supportsUsage": False,
        "supportsCodexSync": False,
        "checkedAt": checked,
    }


def read_doubao_cli_local_for_sync() -> tuple[dict[str, Any], str, str, Path]:
    home = doubao_cli_home_dir()
    status = read_doubao_cli_local_account()
    auth_file = _find_local_auth_file(home)
    if not status["loggedIn"] and auth_file is None:
        raise DoubaoCliAuthError(
            "未检测到已登录的本机豆包 CLI 账号。请先点击「启动本机登录」或在终端执行 doubao login。"
        )

    snapshot: dict[str, Any] | None = None
    file_name = ""
    if auth_file is not None:
        try:
            loaded = json.loads(auth_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                snapshot = loaded
                file_name = auth_file.name
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise DoubaoCliAuthError(f"无法读取本机豆包 CLI 凭据文件（{auth_file.name}）：{exc}") from exc

    details_map = {item["label"]: item["value"] for item in status["details"]}
    uid = details_map.get("用户 ID") or (
        str(snapshot.get("user_id") or snapshot.get("uid") or "").strip() if isinstance(snapshot, dict) else ""
    )
    display = str(status.get("account") or "").strip()
    identity = uid or display
    if not identity:
        seed = json.dumps(snapshot, sort_keys=True, ensure_ascii=False) if snapshot else str(home)
        identity = f"doubao-{hashlib.sha256(seed.encode('utf-8')).hexdigest()[:8]}"

    credential: dict[str, Any] = {
        "identity": identity,
        "account": display or identity,
        "authMode": "doubao_account",
    }
    if snapshot is not None:
        credential["cliFileName"] = file_name
        credential["cliPayload"] = snapshot
    return credential, identity, display or identity, auth_file or home


def apply_doubao_cli_local_account(account: StoredAccount) -> Path:
    home = doubao_cli_home_dir()
    payload = account.credential.get("cliPayload")
    file_name = str(account.credential.get("cliFileName") or "").strip()
    if not isinstance(payload, dict) or not payload or not file_name:
        raise DoubaoCliAuthError(
            "当前保存的豆包 CLI 账号不包含可写回的本地凭据文件（豆包 CLI 可能使用系统安全存储保存登录态）；"
            "请在终端执行 doubao login 切换账号。"
        )
    if "/" in file_name or "\\" in file_name or not file_name.endswith(".json"):
        raise DoubaoCliAuthError("豆包 CLI 凭据文件名无效。")
    target = home / file_name
    atomic_write_text(str(target), json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if os.name != "nt":
        os.chmod(target, 0o600)
    return target


class DoubaoCliLoginManager:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._running = False
        self._last_error = ""

    @property
    def running(self) -> bool:
        with self._lock:
            return self._running

    @property
    def last_error(self) -> str:
        with self._lock:
            return self._last_error

    def start(self) -> dict[str, Any]:
        try:
            active_rt = find_node_runtime()
            argv = doubao_cli_command_argv(runtime=active_rt)
            env = os.environ.copy()
            if active_rt is not None:
                active_rt.configure_env(env)
        except CancellationRequested:
            raise
        except (OSError, ValueError, RuntimeError) as exc:
            raise DoubaoCliAuthError(str(exc)) from exc
        if not argv:
            raise DoubaoCliAuthError(
                "未检测到本机豆包 CLI（doubao）。请先在上方「CLI 安装与更新」中安装，或运行 npm install -g @bytedance/doubao-cli。"
            )
        with self._lock:
            if self._running:
                return {"started": False, "running": True, "message": "本机豆包 CLI 登录窗口已在运行中，请完成扫码或授权。"}
            kwargs: dict[str, Any] = {"cwd": str(Path.home()), "env": env}
            if sys.platform == "win32":
                kwargs["creationflags"] = subprocess.CREATE_NEW_CONSOLE
            try:
                process = subprocess.Popen([*argv, "auth", "login"], **kwargs)
            except OSError as exc:
                raise DoubaoCliAuthError(f"无法启动豆包 CLI 登录进程: {exc}") from exc
            self._running = True
            self._last_error = ""
            threading.Thread(target=self._wait_and_import, args=(process,), name="doubao-cli-login", daemon=True).start()
            return {"started": True, "running": True, "message": "已在本机打开豆包 CLI 登录窗口，请完成扫码或授权。"}

    def _wait_and_import(self, process: subprocess.Popen) -> None:
        error = ""
        try:
            code = process.wait()
            if code != 0:
                error = f"豆包 CLI 登录进程已退出（退出码 {code}）。"
            else:
                try:
                    credential, identity, alias, _source = read_doubao_cli_local_for_sync()
                    save_account("doubao-cli", kind="oauth", credential=credential, identity=identity, alias=alias)
                except DoubaoCliAuthError:
                    pass
        except OSError as exc:
            error = f"等待豆包 CLI 登录完成时出错: {exc}"
        finally:
            with self._lock:
                self._running = False
                self._last_error = error


login_manager = DoubaoCliLoginManager()


__all__ = [
    "DoubaoCliAuthError",
    "apply_doubao_cli_local_account",
    "doubao_cli_executable",
    "doubao_cli_home_dir",
    "login_manager",
    "read_doubao_cli_local_account",
    "read_doubao_cli_local_for_sync",
]
