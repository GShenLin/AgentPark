"""Native first-run UI also used from Settings after the server exits."""
import json
from pathlib import Path
from queue import Empty, Queue
import threading
import tkinter as tk
from tkinter import filedialog, ttk

from .install import STATE, install, locked, plan_update, prepare, recover
from .manifest import atomic_json
from .source import ReleaseSource


def show(root, source_name):
    window = tk.Tk()
    window.title("AgentPark 软件更新")
    window.minsize(690, 330)
    pane = ttk.Frame(window, padding=18)
    pane.pack(fill="both", expand=True)
    pane.columnconfigure(1, weight=1)
    folder = tk.StringVar(value=str(root or ""))
    location = tk.StringVar(value=source_name)
    status = tk.StringVar()
    pending = False
    cancel_wait = threading.Event()
    events = Queue()
    selection = {}

    def choose_root():
        path = filedialog.askdirectory(title="选择含 AgentPark.exe 的目录")
        if path:
            folder.set(path)
            saved = Path(path) / STATE / "source.json"
            if saved.is_file() and not location.get():
                location.set(json.loads(saved.read_bytes()))

    def choose_release():
        path = filedialog.askopenfilename(title="选择发行清单", filetypes=[("发行清单", "*.json")])
        if path:
            location.set(path)

    fields = []
    for row, (title, variable, choose) in enumerate([
        ("安装目录", folder, choose_root), ("更新源", location, choose_release),
    ]):
        ttk.Label(pane, text=title).grid(row=row, column=0, sticky="w", padx=4, pady=5)
        entry = ttk.Entry(pane, textvariable=variable, width=55)
        entry.grid(row=row, column=1, sticky="ew", padx=4)
        browse = ttk.Button(pane, text="浏览…", command=choose)
        browse.grid(row=row, column=2)
        fields.extend([entry, browse])
    ttk.Label(pane, text="可填写 HTTPS 发行清单地址，或选择离线更新包里的 latest.json。").grid(row=2, column=1, sticky="w")
    info = tk.Text(pane, height=7, wrap="word", state="disabled")
    info.grid(row=3, column=0, columnspan=3, sticky="nsew", pady=10)
    pane.rowconfigure(3, weight=1)
    actions = ttk.Frame(pane)
    actions.grid(row=4, column=0, columnspan=3, sticky="w")
    ttk.Label(pane, textvariable=status, wraplength=640).grid(row=5, column=0, columnspan=3, sticky="w")
    buttons = {}

    def update_controls():
        for field in fields:
            field.configure(state="disabled" if pending else "normal")
        for key, btn in buttons.items():
            enabled = (key == "check" or key == "download" and selection.get("available") or
                       key in ("install", "idle") and selection.get("prepared"))
            btn.configure(state="normal" if enabled and not pending else "disabled")

    def invalidate(*args):
        selection.clear()
        update_controls()

    def start(action):
        nonlocal pending
        if not folder.get() or not location.get():
            status.set("请选择安装目录和更新源")
            return
        target = Path(folder.get()).resolve()
        address = location.get()
        selected = selection.copy()
        pending = True
        cancel_wait.clear()
        if action == "idle":
            cancel_button.pack(side="left", padx=3)
        update_controls()

        def work():
            try:
                source = ReleaseSource(address)
                if action == "check":
                    envelope, release = source.load()
                    with locked(target) as state:
                        recover(target, state)
                        plan = plan_update(target, release)
                        atomic_json(state / "source.json", source.location)
                    result = {"envelope": envelope, "available": plan.version > plan.previous}
                    summary = f"当前版本 {plan.previous} → 发行版本 {plan.version}\n{release['notes']}\n更新文件 {plan.describe()['bytes']/1024**2:.1f} MiB"
                    if not result["available"]:
                        summary = f"已是最新版本 {plan.version}。\n{release['notes']}"
                    if plan.conflicts:
                        summary += "\n保留本机修改：" + "、".join(plan.conflicts)
                    events.put(("done", result, summary))
                elif action == "download":
                    with locked(target):
                        prepare(target, selected["envelope"]["release"], source, progress)
                    events.put(("done", {**selected, "prepared": True}, "下载与校验完成，可选择何时重启。"))
                else:
                    result = install(target, selected["envelope"], source, when_idle=action=="idle", report=progress,
                                     cancel=cancel_wait if action == "idle" else None)
                    summary = f"已更新至 {result['version']}。"
                    if result["conflicts"]:
                        summary += "\n保留的本地修改：" + "、".join(result["conflicts"])
                        summary += f"\n新版文件位于 {target / STATE / 'conflicts'}"
                    events.put(("done", {}, summary))
            except Exception as exc:
                events.put(("error", {}, str(exc) or type(exc).__name__))
        threading.Thread(target=work, daemon=False).start()

    def progress(message):
        events.put(("progress", {}, str(message)))

    def poll():
        nonlocal pending
        try:
            while True:
                kind, values, message = events.get_nowait()
                status.set(message if kind == "progress" else "")
                if kind != "progress":
                    cancel_button.pack_forget()
                    info.configure(state="normal")
                    info.delete("1.0", "end")
                    info.insert("1.0", message)
                    info.configure(state="disabled")
                    selection.clear()
                    selection.update(values)
                    pending = False
                    update_controls()
        except Empty:
            window.after(120, poll)

    for action, label in [("check", "检查更新"), ("download", "下载更新"),
                          ("install", "立即重启更新"), ("idle", "图任务结束后更新")]:
        button = ttk.Button(actions, text=label, command=lambda a=action: start(a))
        button.pack(side="left", padx=3)
        buttons[action] = button
    cancel_button = ttk.Button(actions, text="取消等待", command=cancel_wait.set)
    folder.trace_add("write", invalidate)
    location.trace_add("write", invalidate)
    update_controls()
    window.protocol("WM_DELETE_WINDOW", lambda: status.set("更新操作进行中") if pending else window.destroy())
    poll()
    window.mainloop()
