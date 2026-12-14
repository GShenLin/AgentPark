"""Shared status contract between the web server and the detached update worker."""
import json
from dataclasses import asdict, dataclass
from pathlib import Path

from .manifest import atomic_json, safe_path

OFFICIAL_SOURCE = "https://www.agentpark.ren/agentpark/windows/latest.json"
TERMINAL = {"current", "updated", "failed"}


@dataclass
class Progress:
    phase: str
    index: int = 0
    total: int = 0

    def __str__(self):
        if self.phase == "download":
            return f"准备文件 {self.index}/{self.total}"
        return {"waiting": "等待任务完成", "installing": "正在安装更新",
                "stopping": "正在关闭旧版", "verifying": "正在验证新版服务",
                "rollback": "升级失败，正在恢复旧版"}[self.phase]


def status_path(state: Path, job_id: str):
    from uuid import UUID
    return safe_path(state, "jobs/" + UUID(job_id).hex + ".json")


def run_job(root, job_id):
    from .install import STATE, install
    from .source import ReleaseSource
    status = status_path(root / STATE, job_id)
    try:
        source = ReleaseSource(OFFICIAL_SOURCE)
        envelope, _ = source.load()
        result = install(root, envelope, source, when_idle=True,
                         report=lambda progress: atomic_json(status, asdict(progress)))
        phase = "current" if result["previous"] == result["version"] else "updated"
        atomic_json(status, {"phase": phase, "version": result["version"], "conflicts": result["conflicts"]})
    except Exception as exc:
        atomic_json(status, {"phase": "failed", "error": str(exc) or type(exc).__name__})
        raise
