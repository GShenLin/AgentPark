"""Exercise ACP transport errors and cancellation using an actual child process."""
import os
import sys
import threading
import time

import pytest

from src.harness.acp_client import AcpClient
from src.runtime_cancellation import CancellationRequested


def client_for(source, tmp_path, **options):
    return AcpClient([sys.executable, "-u", "-c", source], cwd=str(tmp_path),
                     env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                     cancel_source=options.get("cancel"), on_update=lambda _: None)


@pytest.mark.parametrize("payload,exception,match", [
    ('{"jsonrpc":"2.0","id":1,"error":{"code":-32000,"message":"upstream failed"}}', RuntimeError, "upstream failed"),
    ('{"jsonrpc":"2.0","id":99,"result":{}}', ValueError, "response id"),
    ('{"jsonrpc":"2.0","id":1,"result":"bad"}', ValueError, "must be an object"),
    ('not-json', ValueError, "Expecting value"),
])
def test_transport_never_accepts_invalid_success(tmp_path, payload, exception, match):
    client = client_for(f"import sys; sys.stdin.readline(); print({payload!r})", tmp_path)
    try:
        with pytest.raises(exception, match=match):
            client.request("initialize", {})
    finally:
        client.close()
    assert client.process.poll() is not None


def test_permission_request_is_explicitly_cancelled(tmp_path):
    source = '''import sys,json
sys.stdin.readline()
print(json.dumps({"jsonrpc":"2.0","id":"permission","method":"session/request_permission","params":{}}))
reply=json.loads(sys.stdin.readline())
assert reply["result"]["outcome"]["outcome"] == "cancelled"
'''
    client = client_for(source, tmp_path)
    try:
        with pytest.raises(RuntimeError, match="interactive permission"):
            client.request("session/prompt", {})
    finally:
        client.close()
    assert client.process.returncode == 0


def test_scoped_permission_selects_only_once_option(tmp_path):
    source = '''import sys,json
req=json.loads(sys.stdin.readline())
print(json.dumps({"jsonrpc":"2.0","id":"p","method":"session/request_permission","params":{
    "sessionId":"probe","options":[{"kind":"allow_always","optionId":"all"},{"kind":"allow_once","optionId":"one"}]}}))
assert json.loads(sys.stdin.readline())["result"]["outcome"] == {"outcome":"selected","optionId":"one"}
print(json.dumps({"jsonrpc":"2.0","id":req["id"],"result":{"stopReason":"end_turn"}}))
'''
    client = client_for(source, tmp_path)
    client.allow_tool_once = lambda params: params['sessionId'] == 'probe'
    try:
        assert client.request('session/prompt', {}) == {'stopReason': 'end_turn'}
    finally:
        client.close()


@pytest.mark.parametrize('decision,expected', [('allow_once','once'), ('reject_once','no')])
def test_interactive_permission_roundtrip_continues_prompt(tmp_path, decision, expected):
    source = '''import sys,json
req=json.loads(input())
print(json.dumps({'jsonrpc':'2.0','id':'q','method':'session/request_permission','params':{
    'sessionId':'s','toolCall':{'toolCallId':'read'},'options':[
    {'kind':'allow_always','optionId':'all'}, {'kind':'allow_once','optionId':'once'},
    {'kind':'reject_once','optionId':'no'}]}}))
reply=json.loads(input())
assert reply['id']=='q'
print(json.dumps({'jsonrpc':'2.0','id':req['id'],'result':reply['result']}))
'''
    client = client_for(source, tmp_path)
    try:
        result = client.request('session/prompt', {'sessionId':'s'}, on_permission=lambda _: decision)
        assert result == {'outcome': {'outcome':'selected','optionId':expected}}
    finally:
        client.close()


def test_pending_request_cancellation_stops_child(tmp_path):
    cancel = threading.Event()
    timer = threading.Timer(0.2, cancel.set)
    client = client_for("import sys,time; sys.stdin.readline(); time.sleep(60)", tmp_path,
                        cancel=cancel)
    timer.start()
    started = time.monotonic()
    try:
        with pytest.raises(CancellationRequested):
            client.request("session/prompt", {})
    finally:
        timer.cancel()
        client.close()
    assert client.process.poll() is not None
    assert time.monotonic() - started < 10


def test_drain_updates_captures_async_commands_and_stops_early(tmp_path):
    source = '''import sys, json, time
req = json.loads(sys.stdin.readline())
print(json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": {"sessionId": "s1"}}))
time.sleep(0.05)
print(json.dumps({"jsonrpc": "2.0", "method": "session/update", "params": {
    "sessionId": "s1",
    "update": {
        "sessionUpdate": "available_commands_update",
        "availableCommands": [{"name": "review", "description": "Review diff", "input": {"hint": "<ref>"}}],
    },
}}))
sys.stdin.readline()
'''
    updates = []
    client = AcpClient(
        [sys.executable, "-u", "-c", source],
        cwd=str(tmp_path),
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        on_update=updates.append,
    )
    try:
        assert client.request("session/new", {}) == {"sessionId": "s1"}
        started = time.monotonic()
        client.drain_updates(timeout=3.0, stop_when=lambda: bool(updates))
        elapsed = time.monotonic() - started
        assert len(updates) == 1
        assert updates[0]["update"]["sessionUpdate"] == "available_commands_update"
        assert elapsed < 1.5
    finally:
        client.close()
