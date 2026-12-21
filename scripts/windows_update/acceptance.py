"""Exercise a real old ZIP, offline kit, failed start, rollback and retry on Windows."""
import argparse
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import time
import zipfile

import psutil
from src.node_storage.node_memory_store import append_node_memory_entry
from .manifest import digest
from . import runtime


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("old_zip", type=Path)
    parser.add_argument("kit_zip", type=Path)
    parser.add_argument("scratch", type=Path)
    args = parser.parse_args()
    args.scratch.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="升级验收 ", dir=args.scratch)).resolve()
    root = work / args.old_zip.stem
    with zipfile.ZipFile(args.old_zip) as archive:
        archive.extractall(work)
    kit = work / "offline"
    with zipfile.ZipFile(args.kit_zip) as archive:
        archive.extractall(kit)
    env = {k:v for k,v in os.environ.items() if not k.startswith("AGENTPARK_") and k not in ("PYTHONHOME","PYTHONPATH","ELECTRON_RUN_AS_NODE")}
    env["PYTHONIOENCODING"] = "utf-8"
    for key in ("APPDATA", "LOCALAPPDATA"):
        path = work / key
        path.mkdir()
        env[key] = str(path)
    cfg = root / "config/config.json"
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    settings = json.loads(cfg.read_bytes())
    settings.update(server={"host":"127.0.0.1", "port":port})
    settings["agentNode"]["minSendDelayMs"] = 487
    cfg.write_text(json.dumps(settings, ensure_ascii=False, indent=2), encoding="utf-8")
    skill = root / ".agents/skills/openai-docs/SKILL.md"
    with skill.open("a", encoding="utf-8") as f:
        f.write("\n用户修改的技能说明。\n")
    custom_skill = root / ".agents/skills/private-demo/SKILL.md"
    custom_skill.parent.mkdir()
    custom_skill.write_text("# 私有技能\n", encoding="utf-8")
    cmd = [str(kit/"AgentParkUpdater.exe"), "--root", str(root), "--source", str(kit/"latest.json"), "--action"]
    listener = {"host":"127.0.0.1", "port":port}
    route = "/api/nodes/instances/Companion/memory?graph_id=Companion&history_mode=conversation"
    report = {"old_zip_sha256": digest(args.old_zip), "port":port}
    held = None
    try:
        with (work/"old.log").open("wb") as log:
            child = subprocess.Popen([root/"AgentPark.exe"],cwd=root,env=env,stdout=log,stderr=subprocess.STDOUT,
                                     creationflags=subprocess.CREATE_NO_WINDOW)
        for _ in range(240):
            if child.poll() is not None:
                raise RuntimeError(f"Old release exited. See {work}")
            try:
                if runtime.running(root):
                    break
            except (RuntimeError, psutil.NoSuchProcess):
                pass
            time.sleep(.5)
        before = runtime.api(listener, route)
        messages = Path(before["messages_path"])
        memory = Path(before["memory_path"])
        assert messages.is_relative_to(root) and memory.is_relative_to(root)
        for role, line in [("user","升级后还看得到这句话吗？"),("assistant","这条历史回复需要保留。")]:
            append_node_memory_entry(str(memory),str(messages),role,line)
        history = runtime.api(listener,route)["messages"]
        assert all(t in json.dumps(history,ensure_ascii=False) for t in ["升级后还看得到这句话吗", "这条历史回复需要保留"])
        tracked = [cfg,skill,custom_skill,messages,memory]
        hashes = {str(p.relative_to(root)): digest(p) for p in tracked}
        report["before"] = hashes
        original = digest(root/"AgentPark.exe")
        for fail in (True,False):
            injected = False
            with subprocess.Popen(cmd+["idle"], cwd=kit,env=env,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,
                    encoding="utf-8",creationflags=subprocess.CREATE_NO_WINDOW) as process:
                lines=[]
                for line in process.stdout:
                    line = line.strip()
                    print(line,flush=True)
                    lines.append(line)
                    if fail and "正在验证新版服务" in line:
                        held = socket.socket()
                        held.setsockopt(socket.SOL_SOCKET,socket.SO_EXCLUSIVEADDRUSE,1)
                        held.bind(("127.0.0.1",port))
                        held.listen()
                        injected = True
                    elif held and "正在恢复旧版" in line:
                        held.close()
                        held=None
                status = process.wait()
            assert (status != 0) == fail, (status,lines)
            assert runtime.running(root)["port"] == port
            assert {str(p.relative_to(root)):digest(p) for p in tracked} == hashes
            assert runtime.api(listener, route)["messages"] == history
            if fail:
                assert injected and held is None and any("正在恢复旧版" in line for line in lines)
                assert digest(root/"AgentPark.exe") == original
                report["rollback"] = "original executable, service, chat and all fixture hashes restored"
            else:
                build = runtime.api(listener,"/api/system/update")
                assert build["available"] and build["version"] == json.loads((kit/"latest.json").read_bytes())["release"]["version"]
                report["updated"] = build
                report["after"] = {str(p.relative_to(root)):digest(p) for p in tracked}
                report["conversation"] = history
        check = subprocess.run(cmd+["check"],cwd=kit,env=env,capture_output=True,check=True,
                               creationflags=subprocess.CREATE_NO_WINDOW)
        result=json.loads(check.stdout)
        assert result["previous"] == result["version"] and not result["changes"]
        report["repeat_check"]=result
        (work/"report.json").write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding="utf-8")
        print("PASS",work/"report.json",flush=True)
    finally:
        if held:
            held.close()
        # Scope cleanup to executables from the disposable extraction and kit.
        for proc in psutil.process_iter(["name"]):
            if proc.info["name"].lower() not in ("agentpark.exe","agentparkdesktop.exe","electron.exe","agentparkupdater.exe"):
                continue
            try:
                if Path(proc.exe()).is_relative_to(work):
                    proc.terminate()
            except (psutil.NoSuchProcess,psutil.AccessDenied):
                continue


if __name__ == "__main__":
    main()
