"""Three-way planning and a recoverable, per-installation file transaction."""
from contextlib import contextmanager
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import shutil
import time

from . import runtime
from .job import Progress
from .manifest import MAIN, UPDATER, atomic_json, digest, release_path, safe_path, verified

STATE = ".agentpark-update"


@contextmanager
def locked(root):
    import msvcrt
    if not safe_path(root, MAIN).is_file() and not safe_path(root, STATE + "/transaction/journal.json").is_file():
        raise ValueError("选择的目录中找不到 AgentPark.exe")
    state = safe_path(root, STATE)
    state.mkdir(exist_ok=True)
    with safe_path(state, "lock").open("a+b") as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise RuntimeError("另一个更新器正在操作此安装目录") from exc
        try:
            yield state
        finally:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


def installed(root, release):
    current = safe_path(root, STATE + "/installed.json")
    main_hash = digest(safe_path(root, MAIN))
    if current.exists():
        previous = verified(json.loads(current.read_bytes()))
        if previous["files"][MAIN]["sha256"] != main_hash:
            raise ValueError("安装记录与 AgentPark.exe 不匹配")
        return previous
    # An unpacked full release also supports first use without mutable state.
    for base in [release, *release["legacy"]]:
        if base["files"][MAIN]["sha256"] == main_hash:
            return base
    raise ValueError("当前 AgentPark.exe 与发行清单中的已知版本不匹配")


@dataclass
class Plan:
    previous: int
    version: int
    changes: list = field(default_factory=list)
    conflicts: list = field(default_factory=list)
    required: dict = field(default_factory=dict)

    def describe(self):
        return {"previous": self.previous, "version": self.version, "changes": self.changes,
                "conflicts": self.conflicts, "bytes": sum(e["size"] for e in self.required.values())}


def plan_update(root, release):
    base = installed(root, release)
    plan = Plan(base["version"], release["version"])
    if plan.version < plan.previous:
        raise ValueError("更新源版本低于当前版本")
    old, new = base["files"], release["files"]
    for name in sorted(set(old) | set(new)):
        before, after = old.get(name), new.get(name)
        if before == after:
            continue
        path = safe_path(root, name)
        local = digest(path) if path.exists() else None
        target = after["sha256"] if after else None
        if local == target:
            continue
        if local != (before["sha256"] if before else None) or (name.startswith("config/") and local is not None):
            if name in (MAIN, UPDATER):
                raise ValueError(f"本机程序文件与发行版本不匹配: {name}")
            plan.conflicts.append(name)
        else:
            plan.changes.append(name)
        if after:
            plan.required[target] = after
    return plan


def prepare(root, release, source, report):
    plan = plan_update(root, release)
    cache = safe_path(root, STATE + "/objects")
    cache.mkdir(parents=True, exist_ok=True)
    for index, entry in enumerate(plan.required.values(), 1):
        report(Progress("download", index, len(plan.required)))
        safe_path(cache, entry["sha256"])
        safe_path(cache, entry["sha256"] + ".part")
        source.download(entry, cache)
    return plan


def clear_committed_downloads(state, plan):
    for value in plan.required:
        safe_path(state, "objects/" + value).unlink(missing_ok=True)


def replace_file(source, dest, temp):
    # Copy into the transaction directory on the same volume, then rename.
    shutil.copyfile(source, temp)
    dest.parent.mkdir(parents=True, exist_ok=True)
    os.replace(temp, dest)


def rollback(root, txn, journal):
    for item in reversed(journal["items"]):
        name = release_path(item["path"])
        dest = safe_path(root, name)
        backup = safe_path(txn / "old", name)
        if backup.is_file():
            dest.parent.mkdir(parents=True, exist_ok=True)
            os.replace(backup, dest)
        elif not item["existed"] and dest.exists():
            if digest(dest) != item["target"]:
                raise RuntimeError(f"回退时检测到本地文件已改变: {name}")
            dest.unlink()


def recover(root, state):
    txn = safe_path(state, "transaction")
    journal_path = safe_path(txn, "journal.json")
    if not journal_path.exists():
        if txn.exists():
            raise RuntimeError(f"发现不完整的更新目录，请检查 {txn}")
        return
    journal = json.loads(journal_path.read_bytes())
    committed = safe_path(state, "installed.json")
    if committed.exists() and verified(json.loads(committed.read_bytes()))["version"] == journal["version"]:
        shutil.rmtree(txn)
        return
    runtime.stop(root)
    rollback(root, txn, journal)
    if journal["listener"]:
        runtime.launch(root, journal["listener"], journal["old_health_version"])
    shutil.rmtree(txn)


def install(root, envelope, source, *, when_idle, report, cancel=None):
    release = verified(envelope)
    with locked(root) as state:
        recover(root, state)
        plan = prepare(root, release, source, report)
        if plan.previous == plan.version:
            return plan.describe()
        report(Progress("waiting" if when_idle else "stopping"))
        listener = runtime.stop(root, when_idle=when_idle, cancel=cancel)
        txn = state / "transaction"
        journal = {"version": plan.version, "listener": listener, "items": [],
                   "old_health_version": plan.previous if (state / "installed.json").exists() else None}
        try:
            report(Progress("installing"))
            plan = prepare(root, release, source, lambda _: None)
            txn.mkdir()
            # Flush the complete undo plan before touching any installed file.
            # A directory runtime has thousands of entries. Rewriting the same
            # growing journal for every DLL also races Windows file scanners.
            for name in plan.changes:
                target = release["files"].get(name)
                journal["items"].append({"path": name, "existed": safe_path(root, name).exists(),
                                         "target": target["sha256"] if target else None})
            atomic_json(txn / "journal.json", journal)
            for item in journal["items"]:
                name = item["path"]
                dest = safe_path(root, name)
                backup = safe_path(txn / "old", name)
                if dest.exists():
                    backup.parent.mkdir(parents=True, exist_ok=True)
                    deadline = time.monotonic() + 20
                    while True:
                        try:
                            os.replace(dest, backup)
                            break
                        except PermissionError:
                            if time.monotonic() >= deadline:
                                raise
                            time.sleep(.25)
                if item["target"]:
                    replace_file(state / "objects" / item["target"], dest, txn / "new.tmp")
            for name in plan.conflicts:
                target = release["files"].get(name)
                if target:
                    dest = safe_path(state, f"conflicts/{plan.version}/{name}")
                    replace_file(state / "objects" / target["sha256"], dest, txn / "new.tmp")
            report(Progress("verifying"))
            runtime.launch(root, listener, plan.version)
            atomic_json(state / "result.json", plan.describe())
            atomic_json(state / "source.json", source.location)
            atomic_json(state / "installed.json", envelope)
        except BaseException:
            report(Progress("rollback"))
            if journal["items"]:
                runtime.stop(root)
                rollback(root, txn, journal)
            if listener:
                runtime.launch(root, listener, journal["old_health_version"])
            if txn.exists():
                shutil.rmtree(txn)
            raise
        shutil.rmtree(txn)
        clear_committed_downloads(state, plan)
        return plan.describe()
