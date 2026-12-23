"""Own one native Tauri overlay via atomic local mailboxes, without a web server."""
import json
import os
import re
import subprocess
import threading
import uuid
import time
from pathlib import Path

from src.desktop_host import (
    DESKTOP_HOST_SETUP_HINT,
    desktop_host_env,
    desktop_host_executable,
)


_LEASE_MAILBOX_FILES = frozenset({
    'command.tmp',
    'command.json',
    'stop.tmp',
    'stop.json',
    'pause.tmp',
    'pause.json',
})
_LEASE_RESPONSE_FILE_RE = re.compile(r'response-(?:ready|fatal|[0-9a-f]{32})\.(?:json|tmp)')


def _is_lease_mailbox_file(name: str) -> bool:
    return name in _LEASE_MAILBOX_FILES or _LEASE_RESPONSE_FILE_RE.fullmatch(name) is not None


def _combine_startup_and_cleanup_error(exc: Exception, cleanup_exc: Exception) -> RuntimeError:
    primary = str(exc) if isinstance(exc, RuntimeError) else f'{type(exc).__name__}: {exc}'
    return RuntimeError(f'{primary}; 桌面标注清理失败：{cleanup_exc}')


class AnnotationHost:
    def __init__(self, root: Path):
        self.identity = uuid.uuid4().hex
        if os.name != 'nt':
            raise RuntimeError('桌面标注目前支持 Windows。')
        executable = desktop_host_executable(root)
        if not executable.is_file():
            raise RuntimeError(f'桌面运行环境未安装，请运行 {DESKTOP_HOST_SETUP_HINT}。')
        env = desktop_host_env(root)
        self._lock = threading.Lock()
        self.process = None
        self.mailbox = root / '.runtime/annotations' / self.identity
        self.mailbox.parent.mkdir(parents=True, exist_ok=True)
        self.mailbox.mkdir(exist_ok=False)
        try:
            log_path = root / '.runtime/desktop-annotations.log'
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with log_path.open('ab') as log:
                self.process = subprocess.Popen(
                    [str(executable), f'--annotation-id={self.identity}', f'--owner-pid={os.getpid()}'],
                    cwd=root, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
            ready = self._receive('ready', 15)
            self.displays = ready['displays']
        except BaseException as exc:
            try:
                self.close()
            except Exception as cleanup_exc:
                if isinstance(exc, Exception):
                    raise _combine_startup_and_cleanup_error(exc, cleanup_exc) from cleanup_exc
                exc.add_note(f'桌面标注清理失败：{cleanup_exc}')
                raise exc from cleanup_exc
            raise

    def _read_reply_once(self, response: Path, fatal: Path, identity: str):
        path = fatal if fatal.exists() else response
        raw = path.read_text(encoding='utf-8')
        result = json.loads(raw)
        if result.get('id') == 'fatal':
            raise RuntimeError(result.get('error') or '桌面标注没有确认操作成功。')
        if result.get('id') == identity:
            if result.get('ok') is not True:
                raise RuntimeError(result.get('error') or '桌面标注没有确认操作成功。')
            return result
        return None

    def _raise_if_fatal_reply(self, fatal: Path, deadline: float) -> None:
        while True:
            try:
                if not fatal.exists():
                    return
                raw = fatal.read_text(encoding='utf-8')
            except FileNotFoundError:
                return
            except PermissionError as exc:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise exc
                time.sleep(min(0.03, remaining))
            else:
                result = json.loads(raw)
                if result.get('id') == 'fatal':
                    raise RuntimeError(result.get('error') or '桌面标注没有确认操作成功。')
                return

    def _raise_if_final_error_reply(
        self,
        response: Path,
        fatal: Path,
        identity: str,
        deadline: float,
    ) -> None:
        while True:
            try:
                self._read_reply_once(response, fatal, identity)
                return
            except FileNotFoundError:
                return
            except PermissionError as exc:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise exc
                time.sleep(min(0.03, remaining))

    def _receive(self, identity, timeout):
        deadline = time.monotonic() + timeout
        response = self.mailbox / f'response-{identity}.json'
        fatal = self.mailbox / 'response-fatal.json'
        while time.monotonic() < deadline:
            try:
                result = self._read_reply_once(response, fatal, identity)
            except (FileNotFoundError, PermissionError):
                # Wait for the same acknowledgement. Never resend the command.
                pass
            else:
                if result is not None:
                    exited = self.process.poll() is not None
                    self._raise_if_fatal_reply(fatal, deadline)
                    if exited:
                        raise RuntimeError('桌面标注进程已退出，请重新开启。')
                    if time.monotonic() >= deadline:
                        raise RuntimeError('桌面标注未在限定时间内确认，请重新开启。')
                    return result
            if self.process.poll() is not None:
                self._raise_if_final_error_reply(response, fatal, identity, deadline)
                raise RuntimeError('桌面标注进程已退出，请重新开启。')
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(0.03, remaining))
        exited = self.process.poll() is not None
        self._raise_if_final_error_reply(response, fatal, identity, deadline)
        if exited:
            raise RuntimeError('桌面标注进程已退出，请重新开启。')
        raise RuntimeError('桌面标注未在限定时间内确认，请重新开启。')

    def command(self, payload):
        with self._lock:
            identity = uuid.uuid4().hex
            try:
                temporary = self.mailbox / 'command.tmp'
                temporary.write_text(json.dumps({'id': identity, **payload}, ensure_ascii=False), encoding='utf-8')
                target = self.mailbox / 'command.json'
                deadline = time.monotonic() + 0.5
                while True:
                    try:
                        temporary.replace(target)
                        break
                    except PermissionError:
                        # Electron may briefly hold command.json open while polling on Windows.
                        if time.monotonic() >= deadline or self.process.poll() is not None:
                            raise
                        time.sleep(0.02)
                return self._receive(identity, 5)
            except (OSError, ValueError) as exc:
                raise RuntimeError(f'桌面标注连接已关闭：{exc}') from exc

    def close(self):
        # Terminate only this lease's native host, including in-flight renders.
        process = getattr(self, 'process', None)
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=3)
        if self.mailbox.exists():
            for path in list(self.mailbox.iterdir()):
                if _is_lease_mailbox_file(path.name) and not path.is_symlink() and path.is_file():
                    path.unlink(missing_ok=True)
            self.mailbox.rmdir()
