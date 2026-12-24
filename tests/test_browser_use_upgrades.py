"""Tests for browser-use v1.0.12 engineering upgrades (Items 1-5)."""
from __future__ import annotations

import base64
from io import BytesIO
import os
import subprocess
import sys
import time
import urllib.parse

from PIL import Image
import pytest

from src.computer_use import windows_uia as uia
from src.long_term_memory.privacy import compile_secret_forms, redact
from src.permissions.domain_policy import DomainPolicy, parse_canonical_url
from src.providers.tool_image_input import (
    KEEP_IMAGE_RESULTS,
    PRUNE_IMAGES_AT,
    PRUNED_FRAME_STUB,
    append_chat_tool_images,
)
from src.ptc import PersistentCodeKernel
from src.tool.tool_result_processing import resize_base64_image_result


class _FakeRuntime:
    def __init__(self):
        self.config = {}
        self.messages = [{"role": "system", "content": "sys"}, {"role": "user", "content": "go"}]

    def Message(self, role, content, persist=False, **kwargs):
        self.messages.append({"role": role, "content": content, **kwargs})


def test_batch_image_pruning_preserves_kv_prefix_and_bounds_images():
    rt = _FakeRuntime()
    # Turns 1..16: prefix MUST remain byte-for-byte identical before PRUNE_IMAGES_AT is exceeded
    snapshots = []
    for i in range(PRUNE_IMAGES_AT):
        append_chat_tool_images(rt, [{"base64": f"img{i}", "desktop_frame": "state", "label": f"f{i}"}])
        if snapshots:
            prev = snapshots[-1]
            assert rt.messages[:len(prev)] == prev, f"Prefix mutated at frame {i} before batch prune threshold!"
        snapshots.append(list(rt.messages))

    # Turn 17 triggers ONE batch sweep down to KEEP_IMAGE_RESULTS
    append_chat_tool_images(rt, [{"base64": "img_trigger", "desktop_frame": "state", "label": "trigger"}])
    live_images = [
        m for m in rt.messages
        if isinstance(m.get("content"), list) and any(p.get("type") == "image_url" for p in m["content"])
    ]
    pruned_stubs = [m for m in rt.messages if m.get("content") == PRUNED_FRAME_STUB]
    assert len(live_images) == KEEP_IMAGE_RESULTS
    assert len(pruned_stubs) == PRUNE_IMAGES_AT + 1 - KEEP_IMAGE_RESULTS


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Object test")
def test_ptc_windows_job_object_kills_grandchild_on_close(tmp_path):
    pid_file = tmp_path / "grandchild.pid"
    kernel = PersistentCodeKernel(allowed_tools=set(), tool_dispatcher=lambda *_: None, cwd=tmp_path)
    try:
        res = kernel.run_cell(f"""
import subprocess, sys, pathlib
p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
pathlib.Path({str(pid_file)!r}).write_text(str(p.pid), encoding="utf-8")
print(p.pid)
""")
        assert res.ok
        gc_pid = int(pid_file.read_text(encoding="utf-8").strip())
    finally:
        kernel.close()

    # Wait briefly for kernel/job termination and verify grandchild PID is gone!
    time.sleep(0.3)
    check = subprocess.run(
        ["tasklist", "/FI", f"PID eq {gc_pid}", "/NH"],
        capture_output=True, text=True, check=False,
    )
    assert str(gc_pid) not in check.stdout


def test_uia_layout_compaction_new_diff_markers_and_80_20_truncation():
    uia._PREVIOUS_RUNTIME_IDS.clear()

    class FakeClient:
        def __init__(self, include_popup: bool):
            self.include_popup = include_popup
            self.nodes = {
                "root": dict(index=0, runtime_id=[1, 0], name="App", control_type="Window", automation_id="", rect=[0, 0, 800, 600], enabled=True, visible=True, password=False),
                "pane": dict(index=0, runtime_id=[1, 1], name="", control_type="Pane", automation_id="", rect=[0, 0, 800, 600], enabled=True, visible=True, password=False),
                "group": dict(index=0, runtime_id=[1, 2], name="", control_type="Group", automation_id="", rect=[0, 0, 800, 600], enabled=True, visible=True, password=False),
                "ok_btn": dict(index=0, runtime_id=[1, 3], name="OK", control_type="Button", automation_id="btnOk", rect=[10, 10, 80, 30], enabled=True, visible=True, password=False),
                "popup_btn": dict(index=0, runtime_id=[1, 9], name="Confirm Delete", control_type="Button", automation_id="btnDel", rect=[20, 20, 100, 30], enabled=True, visible=True, password=False),
            }
        def window(self, _): return "root"
        def focused(self): return None
        def runtime_id(self, e): return self.nodes[e]["runtime_id"]
        def record(self, e, idx): return {**self.nodes[e], "index": idx}
        def children(self, e):
            if e == "root": return ["pane"]
            if e == "pane": return ["group"]
            if e == "group": return ["ok_btn", "popup_btn"] if self.include_popup else ["ok_btn"]
            return []

    obs1 = uia._observe(FakeClient(False), 777, True, 100, None)
    # Unnamed Pane & Group wrappers were compacted away!
    assert [e["control_type"] for e in obs1["elements"]] == ["Window", "Button"]
    assert "*" not in obs1["accessibility"]["tree"]

    obs2 = uia._observe(FakeClient(True), 777, True, 100, None)
    # Newly appeared popup button gets '*' prefix!
    assert any(line.strip().startswith("*") and "Confirm Delete" in line for line in obs2["accessibility"]["tree"].splitlines())

    # 80/20 head-tail truncation preserves dialog footer button at the end!
    long_lines = [f"{i} Text Item_{i}_" + ("x" * 60) for i in range(120)] + ["120 Button Save_And_Confirm"]
    fitted = uia.fit_accessibility_tree("\n".join(long_lines), max_chars=2000)
    assert len(fitted) <= 2000
    assert "Item_0_" in fitted
    assert "Save_And_Confirm" in fitted
    assert "controls omitted" in fitted


def test_encoding_aware_secret_redaction_and_vision_image_normalization():
    secret = "My$up3r&Secret+Key=2026!"
    redactor = compile_secret_forms((secret,))
    # Raw, URL-encoded, HTML-escaped, hex, reversed, AND unaligned Base64 (inside Basic user:secret)
    basic_b64 = base64.b64encode(f"alice:{secret}".encode("utf-8")).decode("ascii")
    basic_b64_2 = base64.b64encode(f"ab:{secret}".encode("utf-8")).decode("ascii")
    sample = (
        f"raw={secret} url={urllib.parse.quote(secret, safe='')} "
        f"html={secret.replace('&', '&amp;')} hex={secret.encode().hex()} "
        f"rev={secret[::-1]} b1={basic_b64} b2={basic_b64_2}"
    )
    cleaned = redactor.redact(sample)
    assert secret not in cleaned
    assert urllib.parse.quote(secret, safe="") not in cleaned
    assert secret.encode().hex() not in cleaned
    assert secret[::-1] not in cleaned
    # Inner base64 core inside BOTH unaligned Basic strings must be redacted!
    assert basic_b64 not in cleaned and basic_b64_2 not in cleaned

    # Vision image normalization: 16-bit gray, palette P, and large RGBA -> JPEG composite on white
    img_16 = Image.new("I;16", (64, 64), 32768)
    buf16 = BytesIO()
    img_16.save(buf16, format="PNG")
    res16 = resize_base64_image_result(base64.b64encode(buf16.getvalue()).decode("ascii"))
    out16 = Image.open(BytesIO(base64.b64decode(res16.value)))
    assert out16.mode == "L"
    assert 120 <= out16.getpixel((10, 10)) <= 135  # ~128 mid-gray, NOT clipped to 255!

    img_rgba = Image.new("RGBA", (1600, 1200), (0, 0, 0, 0))  # fully transparent
    buf_rgba = BytesIO()
    img_rgba.save(buf_rgba, format="PNG")
    res_rgba = resize_base64_image_result(base64.b64encode(buf_rgba.getvalue()).decode("ascii"), max_size=(800, 800))
    assert res_rgba.mime_type == "image/jpeg"
    out_rgba = Image.open(BytesIO(base64.b64decode(res_rgba.value)))
    assert out_rgba.size == (800, 600)
    assert out_rgba.getpixel((10, 10))[0] >= 250  # composited on WHITE, not black!


def test_whatwg_domain_policy_blocks_bypasses():
    policy = DomainPolicy(
        allowed_domains=("*.example.com", "docs.python.org/3"),
        prohibited_domains=("admin.example.com",),
        block_private_ips=True,
    )
    assert policy.evaluate("https://api.example.com/v1").allowed is True
    assert policy.evaluate("https://docs.python.org/3/library/").allowed is True
    # Dot-segment traversal bypass blocked!
    assert policy.evaluate("https://docs.python.org/3/%2e%2e/admin").allowed is False
    # Backslash authority confusion bypass blocked!
    assert policy.evaluate(r"https://evil.com\@api.example.com/").allowed is False
    # C0 control char prefix stripped, prohibited subdomain blocked!
    assert policy.evaluate("\x01https://admin.example.com/").allowed is False
    # file:// and hex/octal loopback IPv4 blocked!
    assert policy.evaluate("file:///etc/passwd").allowed is False
    assert parse_canonical_url("http://0x7f.1/secret").host == "127.0.0.1"
    assert parse_canonical_url("http://0177.0.0.1/").host == "127.0.0.1"
    ip_policy = DomainPolicy(block_private_ips=True)
    assert ip_policy.evaluate("http://0x7f.1/secret").allowed is False
    assert ip_policy.evaluate("http://[::ffff:127.0.0.1]/").allowed is False
