"""Cross-process preemptable window lease preventing concurrent Complex Mode controllers from fighting."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import time
from typing import Any
import uuid

from src.workspace_settings import get_workspace_root

_SAFE_KEY_RE = re.compile(r'[^a-zA-Z0-9._-]+')


def default_lease_dir() -> Path:
    return Path(get_workspace_root()) / '.runtime' / 'cu_complex_leases'


class WindowLease:
    """Cooperative generation lease: a newer Complex Mode task on the same window preempts older ones."""

    def __init__(
        self,
        window_id: str,
        *,
        owner: str,
        task_id: str,
        lease_dir: Path | None = None,
    ) -> None:
        self.window_id = str(window_id or '').strip()
        self.owner = owner
        self.task_id = task_id
        self.pid = os.getpid()
        self._dir = lease_dir or default_lease_dir()
        safe_id = _SAFE_KEY_RE.sub('_', self.window_id or 'default').strip('_') or 'default'
        self._path = self._dir / f'win-{safe_id}.json'
        self._claimed = False

    def claim(self) -> None:
        if not self.window_id:
            return
        self._dir.mkdir(parents=True, exist_ok=True)
        payload = {
            'window_id': self.window_id,
            'owner': self.owner,
            'task_id': self.task_id,
            'pid': self.pid,
            'claimed_at': time.time(),
        }
        tmp_path = self._dir / f'{self._path.name}.{self.pid}.{uuid.uuid4().hex[:8]}.tmp'
        replaced = False
        try:
            tmp_path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
            for attempt in range(5):
                try:
                    os.replace(tmp_path, self._path)
                    replaced = True
                    break
                except PermissionError:
                    if attempt >= 4:
                        raise
                    time.sleep(0.025 * (attempt + 1))
        finally:
            if not replaced:
                tmp_path.unlink(missing_ok=True)
        self._claimed = True

    def check_owner(self) -> tuple[bool, dict[str, Any] | None]:
        if not self._claimed or not self.window_id:
            return True, None
        try:
            data = json.loads(self._path.read_text(encoding='utf-8'))
        except (FileNotFoundError, OSError, json.JSONDecodeError):
            return True, None
        if not isinstance(data, dict):
            return True, None
        if data.get('task_id') == self.task_id and int(data.get('pid') or 0) == self.pid:
            return True, None
        return False, data

    @staticmethod
    def preempted_message(rival: dict[str, Any] | None) -> str:
        if not isinstance(rival, dict):
            return 'Yielded window control to a newer Complex Mode task.'
        tid = rival.get('task_id') or 'unknown'
        pid = rival.get('pid') or '?'
        return f'Yielded window control to newer Complex Mode task {tid} (pid {pid}).'

    def release(self) -> None:
        if not self._claimed or not self.window_id:
            return
        try:
            still_owner, _ = self.check_owner()
            if still_owner:
                self._path.unlink(missing_ok=True)
        except OSError:
            pass
        finally:
            self._claimed = False
