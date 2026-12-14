import multiprocessing
import os
import re
import shutil
import threading
import time
from pathlib import Path

from .catalog import Catalog
from .database import Database
from .scanner import begin_scan
from .lease import WorkspaceLease
from .worker import run_pipeline
from .application_sources import ApplicationSources
from .ownership import set_default


ACTIVE_STATUSES = {'queued', 'running', 'stopping'}


class _ThreadWorker:
    """In-process worker handle for embedded runtimes without a Python executable (Android Chaquopy)."""

    def __init__(self, workspace: str, key: str, stop: threading.Event):
        self._stop = stop
        self.exitcode: int | None = None

        def _run() -> None:
            try:
                run_pipeline(workspace, key, stop)
                self.exitcode = 0
            except Exception:
                self.exitcode = 1
                raise

        self._thread = threading.Thread(target=_run, name=f"knowledge-worker-{key}", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def is_alive(self) -> bool:
        return self._thread.is_alive()

    def join(self, timeout: float | None = None) -> None:
        self._thread.join(timeout=timeout)

    def terminate(self) -> None:
        self._stop.set()

    def close(self) -> None:
        return None


class KnowledgeService:
    """One supervised worker process per workspace; large libraries queue durably."""

    def __init__(self, workspace: Path):
        self.catalog = Catalog(workspace)
        self._lock = threading.RLock()
        self._closed = threading.Event()
        self._context = multiprocessing.get_context("spawn")
        self._process = None
        self._stop = None
        self._active = None
        self._active_store = None
        self._thread = None
        self._initialized = threading.Event()
        self.error = ""
        self.application_sources = ApplicationSources(workspace)
        self._lease = WorkspaceLease(Path(workspace) / "data" / "knowledge" / "supervisor.lock")

    def store(self, key, *, initialize=False):
        store = Database(self.catalog.directory(key))
        if initialize or store.path.exists():
            store.initialize()
        return store

    def status(self, key):
        with self._lock:
            return self.store(key).status()

    def list(self):
        with self._lock:
            libraries = self.catalog.list(include_deleting=True)
            for item in libraries:
                item['progress'] = (Database.empty_status('deleting') if item.pop('deleting', False)
                                    else self.store(item['id']).status())
            return {'libraries': libraries, 'worker_error': self.error}

    def start(self):
        with self._lock:
            if self._thread is not None:
                return
            self._lease.acquire()
            self._closed.clear()
            self._initialized.clear()
            self._thread = threading.Thread(target=self._monitor, name="knowledge-supervisor", daemon=True)
            self._thread.start()

    def _monitor(self):
        try:
            # A process lost in a previous application exit resumes from its durable phase.
            for item in self.catalog.list():
                if not self.store(item['id']).path.exists():
                    continue
                with self.store(item["id"]).connect() as db:
                    db.execute("UPDATE job SET status='queued' WHERE status IN ('running','stopping')")
            self._initialized.set()
            while not self._closed.is_set():
                with self._lock:
                    if self._process is not None and not self._process.is_alive():
                        self._process.join()
                        # The library can switch generations after the worker finishes but before it is reaped.
                        with self._active_store.connect() as db:
                            db.execute("UPDATE job SET status='failed',error=? WHERE status IN ('running','stopping')",
                                       (f"索引进程退出，exit code {self._process.exitcode}；可继续任务",))
                        self._process.close()
                        self._process = self._stop = self._active = self._active_store = None
                    if self._process is None:
                        for item in self.catalog.list():
                            store = self.store(item['id'])
                            if not store.path.exists():
                                if not self.application_sources.has_sources(item['id']):
                                    continue
                                store.initialize()
                                with store.connect() as db:
                                    db.execute("UPDATE job SET status='queued',phase='parse' WHERE id=1")
                            state = store.status()
                            if (state['status'] in {'idle', 'completed', 'completed_with_errors'}
                                    and self.application_sources.pending(item['id'])):
                                # The worker registers snapshots; the durable request is acknowledged there.
                                with store.connect() as db:
                                    db.execute("UPDATE job SET status='queued',phase='parse',error='' WHERE id=1")
                            if store.status()["status"] == "queued":
                                self._active = item["id"]
                                self._active_store = store
                                if os.environ.get("AGENTPARK_ANDROID_APP") == "1":
                                    self._stop = threading.Event()
                                    self._process = _ThreadWorker(str(self.catalog.workspace), self._active, self._stop)
                                else:
                                    self._stop = self._context.Event()
                                    self._process = self._context.Process(target=run_pipeline, args=(
                                        str(self.catalog.workspace), self._active, self._stop), daemon=True)
                                self._process.start()
                                break
                self._closed.wait(1)
        except Exception as exc:
            self.error = f"Knowledge supervisor failed: {type(exc).__name__}: {exc}"
            self._initialized.set()

    def operate(self, key, action):
        with self._lock:
            config = self.catalog.get(key)
            if config.source_mode == 'application' and not self.application_sources.has_sources(key):
                raise ValueError('知识库暂无资料，首次入库后自动建立索引')
            self.start()
            if not self._initialized.wait(30):
                raise RuntimeError("Knowledge supervisor startup timed out")
            if self.error:
                raise RuntimeError(self.error)
            store = self.store(key, initialize=True)
            state = store.status()
            active = self._active == key and self._process is not None and self._process.is_alive()
            if action == "pause":
                if active:
                    self._stop.set()
                with store.connect() as db:
                    db.execute("UPDATE job SET status=? WHERE id=1", ("stopping" if active else "paused",))
            elif active or state["status"] == "queued":
                raise RuntimeError("知识库任务已在运行或排队")
            elif action == "scan":
                if state["phase"] != "idle" and state["status"] not in {"idle", "completed", "completed_with_errors"}:
                    raise RuntimeError("请先继续当前任务；完成后可启动增量扫描")
                begin_scan(store)
            elif action == "retry":
                if state["phase"] in {"scan", "prune"}:
                    raise RuntimeError("请先继续并完成目录扫描")
                with store.connect() as db:
                    db.execute("UPDATE documents SET state='pending',error='' WHERE state='error'")
                    db.execute("UPDATE job SET status='queued',phase='parse',error='' WHERE id=1")
            elif action == "resume":
                if state["phase"] == "idle":
                    raise ValueError("没有待继续的任务，请启动增量扫描")
                with store.connect() as db:
                    db.execute("UPDATE job SET status='queued',error='' WHERE id=1")
            else:
                raise ValueError("未知操作")
            self.start()
            return store.status()

    def update(self, key, payload):
        with self._lock:
            if self.store(key).status()["status"] in ACTIVE_STATUSES:
                raise RuntimeError("请暂停索引任务后修改配置")
            return self.catalog.update(key, payload)

    def rename(self, key, name):
        with self._lock:
            return self.catalog.rename(key, name)

    def delete(self, key):
        if not re.fullmatch(r'[0-9a-f]{32}', key):
            raise KeyError('知识库不存在')
        try:
            self.catalog.with_index_lock(key, lambda: self._delete_locked(key))
        except OSError as exc:
            raise RuntimeError(f'无法清理知识库文件，请检查文件占用或权限后重试：{exc}') from exc
        return {'ok': True}

    def _delete_locked(self, key):
        with self._lock:
            temporary_lease = self._thread is None
            if temporary_lease:
                self._lease.acquire()
            try:
                if not temporary_lease and not self._initialized.wait(30):
                    raise RuntimeError('知识库索引服务仍在启动，请稍后重试')
                self._delete_idle(key)
            finally:
                if temporary_lease:
                    self._lease.close()

    def _delete_idle(self, key):
        pending = self.catalog.deletion_pending(key)
        root = self.catalog.index_root(key)
        if root.is_symlink() or (hasattr(root, 'is_junction') and root.is_junction()):
            raise RuntimeError('知识库索引目录不能是链接，请检查工作区存储')
        if not pending:
            if self._active == key or self.store(key).status()['status'] in ACTIVE_STATUSES:
                raise RuntimeError('请先暂停索引任务并等待其停止后再删除')
        index_path = root.resolve()
        for item in self.catalog.list(include_deleting=True):
            if item['source_mode'] == 'directory' and Path(item['folder']).resolve().is_relative_to(index_path):
                raise RuntimeError('索引目录内包含已配置的资料文件夹，请先移出原始资料再删除知识库')
        self.application_sources.delete_library(self.catalog, key)
        if root.exists():
            shutil.rmtree(root)
        self.catalog.finish_delete(key)

    def set_default(self, key):
        with self._lock:
            for item in self.catalog.list():
                if not item['index_configured'] and self.status(item['id'])['status'] in ACTIVE_STATUSES:
                    raise RuntimeError('请先等待或暂停正在处理的关键词索引，再应用默认索引配置')
            return set_default(self.catalog, key)

    def test_embedding(self, key):
        from .embedding import Embedder

        with self._lock:
            if self.store(key).status()["status"] in ACTIVE_STATUSES:
                raise RuntimeError("索引任务正在运行，请暂停后测试模型")
            config = self.catalog.get(key)
            if not config.index_configured:
                raise ValueError('请先配置知识库的向量模型')
            dimensions = Embedder(config, workspace=self.catalog.workspace).detect_dimensions()
            self.catalog.bind_dimensions(key, dimensions)
            return {"ok": True, "dimensions": dimensions}

    def close(self):
        self._closed.set()
        if self._thread:
            self._thread.join(timeout=3)
        with self._lock:
            if self._process:
                was_stopping = self._active_store.status()["status"] == "stopping"
                self._stop.set()
                self._process.join(timeout=3)
                if self._process.is_alive():
                    self._process.terminate()
                    self._process.join(timeout=3)
                if self._process.is_alive():
                    raise RuntimeError("Knowledge worker did not stop")
                with self._active_store.connect() as db:
                    db.execute("UPDATE job SET status=? WHERE status IN ('paused','running','stopping')",
                               ("paused" if was_stopping else "queued",))
                self._process.close()
                self._process = self._stop = self._active = self._active_store = None
            self._thread = None
            self._lease.close()
