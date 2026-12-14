"""Exercise the running web server, real node runners and configured LLMs.

Creates a separate graph and working directories; never reuses business nodes.
Results retain queue snapshots and conversation records for manual inspection.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.providers.curl_transport import CurlHttpTransport

TYPES = {"agent": "agent_node", "hermes_agent": "hermes_agent_node",
         "codex": "codex_node", "claude": "claude_node", "pi": "pi_node",
         "openclaw": "openclaw_node", "deepseek_harness": "deepseek_harness_node",
         "minimax_code": "minimax_code_node", "opencode": "opencode_node",
         "antigravity": "antigravity_node"}


class Probe:
    def __init__(self, args):
        self.args = args
        self.transport = CurlHttpTransport()
        self.graph = "QueueAcceptance-" + uuid.uuid4().hex[:8]
        self.root = Path(args.output).resolve() / self.graph
        self.root.mkdir(parents=True)
        self.rows = []

    def api(self, path, payload=None, *, method=None, expected=200):
        response = self.transport.request(
            url=self.args.base.rstrip("/") + path,
            method=method or ("POST" if payload is not None else "GET"),
            headers={"Content-Type": "application/json"},
            body=json.dumps(payload).encode() if payload is not None else None,
            timeout_sec=30)
        if response.status_code != expected:
            raise RuntimeError(f"{path}: HTTP {response.status_code}: {response.body[:1200]}")
        return response.json()

    def node_api(self, node, suffix, payload=None, **kwargs):
        return self.api(f"/api/nodes/instances/{node}/{suffix}?graph_id={self.graph}", payload, **kwargs)

    def emit(self, node, text):
        return self.api(f"/api/graphs/{self.graph}/emit", {"from_id": node, "payload": text})

    def change(self, node, item, action, **kwargs):
        return self.node_api(node, "message-queue/" + item["id"],
                             {"action": action, "revision": item["revision"], **kwargs})

    def wait(self, condition, timeout, label):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            value = condition()
            if value:
                return value
            time.sleep(.4)
        raise TimeoutError(label)

    def run_node(self, node):
        start = time.monotonic()
        work = self.root / node
        work.mkdir()
        started = work / "started.txt"
        (work / "slow_probe.py").write_text(
            "import time\nfrom pathlib import Path\n"
            "Path(__file__).with_name('started.txt').write_text('started')\n"
            "time.sleep(20)\nprint('LOCAL_WAIT_FINISHED')\n", encoding="utf-8")
        result = self.api("/api/nodes/instances", {
            "node_id": node, "type_id": TYPES[node], "graph_id": self.graph,
            "name": "队列实测 " + node})
        config_path = Path(result["config_path"])
        fields = {"provider_id": self.args.provider, "model": self.args.model,
                  "working_path": str(work), "web_search": "disabled", "thinking": "disabled",
                  "reasoning_effort": "high", "tools": ["console_tools"],
                  "mcp_servers": [], "skills": [], "plugins": [],
                  "permission_mode": "bypassPermissions", "sandbox": "workspace-write",
                  "native_auto_approve": True,
                  "instruction": "This is an isolated message-delivery acceptance test. "
                  "Use only the requested local command. Do not inspect other directories, "
                  "contact external services, install software or change settings. "
                  "When receiving follow-up instructions, obey the most recent one exactly."}
        self.node_api(node, "config", {"fields": fields})
        nonce = uuid.uuid4().hex[:10]
        marks = {key: key.upper() + "_" + nonce for key in ["original", "old", "edited", "deleted", "now", "tail"]}
        command = f'python "{work / "slow_probe.py"}"'
        initial = (f"Execute this local command exactly once using your native shell tool: {command}. "
                   "Wait for it to finish; do not start another command. "
                   f"Then reply only {marks['original']}. If a new instruction arrives, use it instead.")
        initial_receipt = self.emit(node, initial)
        row = {"node": node, "graph": self.graph, "provider": self.args.provider,
               "model": self.args.model, "markers": marks, "config_path": str(config_path),
               "initial_trace_id": initial_receipt["trace_id"]}
        try:
            def tool_started():
                if started.exists():
                    return True
                if time.monotonic() - start > 5:
                    q = self.node_api(node, "message-queue")
                    if q["state"] == "idle" and not q["items"]:
                        raise RuntimeError("Node settled without running the requested tool")
                return False
            self.wait(tool_started, 100, "Real node did not start the requested local tool")
            row["tool_started_seconds"] = round(time.monotonic() - start, 2)
            assert self.node_api(node, "message-queue")["state"] == "working"
            for key in ["old", "deleted", "now", "tail"]:
                self.emit(node, "Reply only " + marks[key] + ". Do not run tools.")
            queue = self.node_api(node, "message-queue")
            assert len(queue["items"]) == 4, queue
            row["before"] = queue
            edit, delete, immediate, tail = queue["items"]
            self.change(node, edit, "edit", text="Reply only " + marks["edited"] + ". Do not run tools.")
            self.change(node, delete, "delete")
            # A stale editor must never overwrite a newer revision.
            self.node_api(node, "message-queue/" + edit["id"],
                          {"action": "delete", "revision": edit["revision"]}, expected=409)
            history_path = config_path.with_name("messages.jsonl")
            queued_history = history_path.read_text(encoding="utf-8")
            assert not any(marks[key] in queued_history for key in ["old", "edited", "deleted", "now", "tail"])
            if node == "antigravity":
                self.node_api(node, "message-queue/" + immediate["id"],
                              {"action": "send_now", "revision": immediate["revision"]}, expected=409)
                row["immediate"] = "unsupported_confirmed"
            else:
                row["released"] = self.change(node, immediate, "send_now")
                row["release_seconds"] = round(time.monotonic() - start, 2)
            def settled():
                q = self.node_api(node, "message-queue")
                return q if q["state"] == "idle" and not q["items"] else None
            row["settled"] = self.wait(settled, self.args.timeout, "Queue did not settle")
            records = [json.loads(line) for line in history_path.read_text(encoding="utf-8").splitlines() if line.strip()]
            (work / "conversation.json").write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")
            users = [record for record in records if record.get("role") == "user"]
            assistants = [record for record in records if record.get("role") == "assistant"]
            user_text = json.dumps(users, ensure_ascii=False)
            assistant_text = json.dumps(assistants, ensure_ascii=False)
            for key in ["old", "deleted"]:
                assert marks[key] not in user_text + assistant_text, key + " leaked"
            expected = ["edited", "now", "tail"] if node == "antigravity" else ["now", "edited", "tail"]
            positions = [user_text.index(marks[key]) for key in expected]
            assert positions == sorted(positions), "User delivery order mismatch"
            for key in expected:
                assert marks[key] in assistant_text, "Model did not acknowledge " + key
            if node != "antigravity":
                response = next(record for record in assistants if marks["now"] in json.dumps(record))
                assert response.get("trace_id") == initial_receipt["trace_id"], "Immediate input started a separate node run"
                row["immediate_same_run"] = True
            positions = [assistant_text.index(marks[key]) for key in expected]
            assert positions == sorted(positions), "Assistant response order mismatch"
            row.update(status="passed", assistant_records=assistants)
        except Exception as exc:
            row.update(status="failed", error=f"{type(exc).__name__}: {exc}")
            row["last_queue"] = self.node_api(node, "message-queue")
            row["last_live"] = self.node_api(node, "live")
            self.node_api(node, "control", {"action": "stop"})
        row["seconds"] = round(time.monotonic() - start, 2)
        (work / "result.json").write_text(json.dumps(row, ensure_ascii=False, indent=2), encoding="utf-8")
        self.rows.append(row)
        (self.root / "summary.json").write_text(json.dumps(self.rows, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps({k: row[k] for k in ["node", "status", "seconds", "error"] if k in row}), flush=True)

    def run(self):
        self.api(f"/api/graphs/{self.graph}", {"graph": {"id": self.graph,
                 "name": "消息队列真实验收", "nodes": [], "output_routes": {}}})
        print(json.dumps({"graph": self.graph, "evidence": str(self.root)}), flush=True)
        for node in self.args.harness or TYPES:
            self.run_node(node)
        return int(any(row["status"] != "passed" for row in self.rows))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="http://127.0.0.1:8788")
    parser.add_argument("--provider", default="deepseek")
    parser.add_argument("--model", default="deepseek-v4-flash")
    parser.add_argument("--timeout", type=float, default=150)
    parser.add_argument("--output", default=".runtime/message-queue-live")
    parser.add_argument("--harness", action="append", choices=list(TYPES))
    return Probe(parser.parse_args()).run()


if __name__ == "__main__":
    raise SystemExit(main())
