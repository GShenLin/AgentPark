"""Build portable clients exclusively from one Git snapshot and a signed baseline."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile

from scripts.publish_clients import fetch
from scripts.windows_update.manifest import verified
from scripts.windows_update.publish import legacy

WIN_VERSION = r"(?m)^WINDOWS_BUILD = (\d+)$"
ANDROID_CODE = r"(?m)^ *versionCode (\d+)$"
ANDROID_NAME = r"(?m)^ *versionName '([0-9]+\.[0-9]+\.[0-9]+)'$"
PUBLIC_CONFIG = "config/config.json"
DESKTOP_ASSETS = "desktop/node-window/assets"
DESKTOP_HOST = "desktop/tauri-host"
DESKTOP_HOST_BIN = "desktop/tauri-host/bin/AgentParkDesktop.exe"
ASSET_DIRS = (".agents/skills", "agent", "docs", "nodes", "functions", "theme", "plugins", "prompt", "instruction")


def version_field(text, pattern):
    matches = list(re.finditer(pattern, text))
    if len(matches) != 1:
        raise ValueError(f"Expected exactly one version field matching {pattern}")
    return matches[0]


def stamp(path, pattern, value):
    text = path.read_text(encoding="utf-8")
    start, end = version_field(text, pattern).span(1)
    path.write_text(text[:start] + str(value) + text[end:], encoding="utf-8")


def baseline_zip(root, release, scratch):
    version = release["version"]
    name = f"AgentPark-Windows-x64-{version}.zip"
    local = root / f"dist/AgentPark-Windows-{version}" / name
    archive = local if local.is_file() else scratch / name
    if archive != local:
        if fetch("windows/" + name, output_file=archive, timeout_sec=1800).status_code != 200:
            raise RuntimeError("未能下载当前 Windows 基线包。")
    with zipfile.ZipFile(archive) as z:
        if verified(json.loads(z.read(archive.stem + "/.agentpark-update/installed.json"))) != release:
            raise ValueError("Windows 基线包与公网签名清单不一致。")
    return archive


def stage_distribution_defaults(source, base, release):
    """Materialize public build inputs in the archived source, never from the local workspace."""
    with zipfile.ZipFile(base) as archive:
        data = archive.read(base.stem + "/" + PUBLIC_CONFIG)
    if hashlib.sha256(data).hexdigest() != release["files"][PUBLIC_CONFIG]["sha256"]:
        raise ValueError(f"Windows signed baseline file failed verification: {PUBLIC_CONFIG}")
    target = source / PUBLIC_CONFIG
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)


def payload(source, tree, scratch):
    # A verified older baseline can still contain deployment-specific trust.
    (tree / "deploy/peer-network/client-trust/AgentPark-Root-CA.crt").unlink(missing_ok=True)
    (tree / "deploy/peer-network/client-trust/certificate-info.json").unlink(missing_ok=True)
    (tree / "config/coordinator-pin.local.json").unlink(missing_ok=True)
    for name in ASSET_DIRS:
        dest = tree / name
        if dest.exists():
            shutil.rmtree(dest)
        if (source / name).is_dir():
            shutil.copytree(source / name, dest)
    desktop_root = tree / "desktop"
    if desktop_root.exists():
        shutil.rmtree(desktop_root)
    if (source / DESKTOP_ASSETS).is_dir():
        shutil.copytree(source / DESKTOP_ASSETS, tree / DESKTOP_ASSETS)
    host_src = source / DESKTOP_HOST
    built_exe = source / DESKTOP_HOST_BIN
    if not built_exe.is_file():
        ps = ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File",
              str(source / "scripts/ensure_node_window_runtime.ps1"), "-WorkspaceRoot", str(source)]
        subprocess.run(ps, cwd=source, check=True)
    target_exe = tree / DESKTOP_HOST_BIN
    target_exe.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(built_exe, target_exe)
    subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File",
         str(source / "scripts/build_native_rust.ps1"), "-WorkspaceRoot", str(source), "-PythonExe", sys.executable],
        cwd=source, check=True,
    )
    for name in ("SOUL.md", "IDENTITY.md", "config/modelProvider.README.md"):
        shutil.copyfile(source / name, tree / name)
    config = json.loads((source / PUBLIC_CONFIG).read_bytes())
    for private in ("network", "mcpServers"):
        config.pop(private, None)
    (tree / PUBLIC_CONFIG).write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def build(root, state, plan, release, windows, android, updater):
    key = Path(os.environ["LOCALAPPDATA"]) / "AgentPark/ReleaseSigning/windows-ed25519.key"
    if not key.is_file():
        raise FileNotFoundError(f"Windows 发布签名密钥不存在：{key}")
    with tempfile.TemporaryDirectory(dir=state, prefix="build-") as folder:
        scratch = Path(folder)
        source = scratch / "src"
        archive = scratch / "source.zip"
        subprocess.run(["git", "archive", "--format=zip", "-o", archive, plan["commit"]], cwd=root, check=True)
        with zipfile.ZipFile(archive) as z:
            z.extractall(source)
        stamp(source / "src/windows_package_update.py", WIN_VERSION, plan["win"])
        gradle = source / "android/app/build.gradle"
        stamp(gradle, ANDROID_CODE, plan["code"])
        stamp(gradle, ANDROID_NAME, plan["name"])
        base = baseline_zip(root, release, scratch)
        stage_distribution_defaults(source, base, release)
        ps = ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File"]
        # Windows PowerShell must resolve its own Utility module when the BAT
        # inherits PSModulePath from PowerShell 7 or an embedded shell.
        ps_env = os.environ.copy()
        modules = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/Modules"
        ps_env["PSMODULEPATH"] = os.pathsep.join(filter(None, (str(modules), ps_env.get("PSMODULEPATH"))))
        subprocess.run(["npm.cmd", "ci", "--prefer-offline", "--no-audit"], cwd=source / "webui", check=True)
        if not windows.exists():
            tree = scratch / "payload"
            tree.mkdir()
            if legacy(base, release["version"], tree)["files"] != release["files"]:
                raise ValueError("Windows 基线文件与签名清单不一致。")
            payload(source, tree, scratch)
            subprocess.run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--distpath", tree,
                            "--workpath", scratch / "remote-build", "AgentParkRemote.spec"], cwd=source, check=True)
            subprocess.run([*ps, source / "scripts/build_windows_release.ps1", "-BaselineZip", base,
                            "-BaselineVersion", str(release["version"]), "-Key", key, "-Notes", plan["notes"],
                            "-Payload", tree, "-Python", sys.executable, "-UpdaterPython", updater],
                           cwd=source, env=ps_env, check=True)
            built = source / "dist" / windows.name
            kit = built / f"AgentPark-Update-{release['version']}-to-{plan['win']}.zip"
            subprocess.run([sys.executable, "-X", "utf8", "-m", "scripts.windows_update.acceptance",
                            base, kit, scratch / "acceptance"], cwd=source, check=True)
            windows.parent.mkdir(parents=True, exist_ok=True)
            built.rename(windows)
        if not android.exists():
            built = scratch / "apk"
            subprocess.run([*ps, source / "scripts/build_android.ps1", "-OutputDirectory", built],
                           cwd=source, env=ps_env, check=True)
            android.parent.mkdir(parents=True, exist_ok=True)
            built.rename(android)
