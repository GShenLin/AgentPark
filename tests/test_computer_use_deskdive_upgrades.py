"""Tests for DeskDive-inspired upgrades: destructive safety gate, repeat-action breaker, Chat Completions vision, and diagnostics."""
from __future__ import annotations

import json
from types import SimpleNamespace

from PIL import Image
import pytest

from src.computer_use.diagnostics import diagnose_desktop_environment
from src.computer_use.fast_actor import FastActorConfig, FastActorDecision, FastDesktopActor, vision_client
from src.computer_use.fast_actor.safety_gate import RepeatActionGuard, classify_step_risk
from src.computer_use.fast_actor.vision_chat_compat import (
    chat_completions_thinking_disabled,
    uses_chat_completions_api,
)
from src.computer_use.human_guard import Win32LowLevelInputMonitor
from src.computer_use.service import ComputerUseService
from src.providers.curl_types import CurlResponse


WINDOW = {
    'id': 77,
    'app': 'process:C:\\Demo\\editor.exe',
    'pid': 770,
    'process_started': 'now',
    'title': 'Demo Editor',
    'is_foreground': True,
}


class AnimatedBackend:
    """Changes background pixels every capture so pixel-diff stall detection alone never fires."""

    def __init__(self) -> None:
        self.window = dict(WINDOW)
        self.rect = (0, 0, 1000, 800)
        self.actions: list[tuple[str, dict]] = []
        self.frame = 0

    def list_windows(self):
        return [dict(self.window)]

    def resolve(self, window):
        return dict(self.window)

    def rectangle(self, window):
        return self.rect

    def observe(self, window, include_text, max_elements, cancel):
        elements = [
            {'index': 0, 'runtime_id': [1, 1], 'control_type': 'Button', 'name': 'Delete Account', 'rect': [10, 10, 100, 40],
             'enabled': True, 'visible': True, 'password': False},
            {'index': 1, 'runtime_id': [1, 2], 'control_type': 'Button', 'name': '确认发送', 'rect': [110, 10, 200, 40],
             'enabled': True, 'visible': True, 'password': False},
            {'index': 2, 'runtime_id': [1, 3], 'control_type': 'Button', 'name': 'Preview', 'rect': [210, 10, 300, 40],
             'enabled': True, 'visible': True, 'password': False},
        ] if include_text else []
        tree = '\n'.join(f"{e['index']} {e['control_type']} {e['name']}" for e in elements) if include_text else None
        return {'elements': elements, 'focus': [1, 3], 'accessibility': {'tree': tree, 'elements': elements} if include_text else None}

    def capture(self, window, cancel, mode):
        self.frame += 1
        shade = (self.frame * 53) % 250
        return Image.new('RGB', (1000, 800), (shade, (shade + 30) % 250, (shade + 60) % 250))

    def activate(self, window):
        self.window['is_foreground'] = True

    def act(self, method, window, observation, args, cancel):
        self.actions.append((method, dict(args)))
        return None


def _patch_hooks(monkeypatch):
    monkeypatch.setattr(Win32LowLevelInputMonitor, 'start', lambda _: True)
    monkeypatch.setattr(Win32LowLevelInputMonitor, 'stop', lambda _: None)


def test_classify_step_risk_blocks_destructive_chords_shell_and_labels():
    elements = [
        {'name': 'Delete Project'},
        {'name': '立即支付'},
        {'name': 'Open Settings'},
    ]
    assert classify_step_risk({'action': 'press_key', 'key': 'Delete'}) is not None
    assert classify_step_risk({'action': 'press_key', 'key': 'Control_L+Return'}) is not None
    assert classify_step_risk({'action': 'press_key', 'key': 'Alt+F4'}) is not None
    assert classify_step_risk({'action': 'press_key', 'key': 'Control_L+c'}) is None

    assert classify_step_risk({'action': 'type_text', 'text': 'rm -rf ./build'}) is not None
    assert classify_step_risk({'action': 'type_text', 'text': 'Remove-Item C:\\temp\\a'}) is not None
    assert classify_step_risk({'action': 'type_text', 'text': 'hello format_name model'}) is None

    assert classify_step_risk({'action': 'perform_secondary_action', 'element_index': 0}, elements=elements) is not None
    assert classify_step_risk({'action': 'perform_secondary_action', 'element_index': 1}, elements=elements) is not None
    assert classify_step_risk({'action': 'perform_secondary_action', 'element_index': 2}, elements=elements) is None


def test_actor_safety_gate_pauses_before_dispatching_destructive_action(monkeypatch):
    _patch_hooks(monkeypatch)
    backend = AnimatedBackend()
    service = ComputerUseService(backend)
    cfg = FastActorConfig(enable_hud=False, max_steps=3, settle_ms=0, mode='background')

    def decide(**kw):
        return FastActorDecision(
            kind='act_sequence',
            summary='click delete',
            steps=[{'action': 'perform_secondary_action', 'element_index': 0, 'secondary_action': 'invoke'}],
        )

    actor = FastDesktopActor(service, SimpleNamespace(decide=decide), config=cfg)
    result = actor.run(owner='owner', goal='Clean up demo', window_hint='Demo')
    assert result.status == 'needs_confirmation'
    assert 'Delete Account' in (result.confirmation_reason or '')
    assert backend.actions == []


def test_streaming_safety_gate_blocks_destructive_step_mid_stream(monkeypatch):
    _patch_hooks(monkeypatch)
    backend = AnimatedBackend()
    service = ComputerUseService(backend)
    cfg = FastActorConfig(enable_hud=False, max_steps=3, settle_ms=0, use_websocket=False, stream_steps=True)
    client = vision_client.OpenAIResponsesFastVisionClient(cfg, provider_config={'provider': 'openai', 'apiKey': 'test'})
    monkeypatch.setattr(
        vision_client,
        'resolve_provider_request_credentials',
        lambda _cfg: SimpleNamespace(base_url='https://example.invalid/v1', headers={'Authorization': 'Bearer test'}),
    )

    def fake_sse(**kwargs):
        full_json = json.dumps({
            'kind': 'act_sequence',
            'summary': 'send message',
            'steps': [{'action': 'press_key', 'key': 'Control_L+Return'}],
        })
        yield json.dumps({'type': 'response.function_call_arguments.delta', 'delta': full_json})
        yield json.dumps({
            'type': 'response.completed',
            'response': {
                'status': 'completed',
                'output': [{'type': 'function_call', 'name': 'desktop_step', 'status': 'completed', 'arguments': full_json}],
            },
        })

    monkeypatch.setattr(client._transport, 'stream_sse_data', fake_sse)
    actor = FastDesktopActor(service, client, config=cfg)
    result = actor.run(owner='owner', goal='Draft message', window_hint='Demo')
    assert result.status == 'needs_confirmation'
    assert 'Control_L+Return' in (result.confirmation_reason or '')
    assert backend.actions == []


def test_repeat_action_guard_breaks_stuck_loop_despite_animated_screen(monkeypatch):
    _patch_hooks(monkeypatch)
    backend = AnimatedBackend()
    service = ComputerUseService(backend)
    cfg = FastActorConfig(enable_hud=False, max_steps=8, settle_ms=0, stalled_limit=3)
    turn = 0

    def decide(**kw):
        nonlocal turn
        turn += 1
        # Click slightly jittered within 1% of 1000x800 every turn while screen animates!
        return FastActorDecision(
            kind='act_sequence',
            summary='click stuck button',
            steps=[{'action': 'click', 'x': 250 + (turn % 2) * 4, 'y': 200}],
        )

    actor = FastDesktopActor(service, SimpleNamespace(decide=decide), config=cfg)
    result = actor.run(owner='owner', goal='Click button', window_hint='Demo')
    assert result.status == 'stalled'
    assert 'Repeated the same action 4 times' in result.summary
    assert len(backend.actions) == 4


def test_chat_completions_adapter_supports_any_openai_compatible_vision_endpoint(monkeypatch):
    assert uses_chat_completions_api({'type': 'openai_chat', 'baseUrl': 'http://127.0.0.1:11434/v1'}) is True
    assert uses_chat_completions_api({'type': 'openai', 'apiStyle': 'chat_completions'}) is True
    assert uses_chat_completions_api({'type': 'openai', 'authMode': 'codex'}) is False

    cfg = FastActorConfig(model='qwen2.5-vl', use_websocket=False)
    client = vision_client.OpenAIResponsesFastVisionClient(
        cfg,
        provider_config={'type': 'openai_chat', 'baseUrl': 'http://127.0.0.1:11434/v1', 'apiKey': 'local'},
    )
    monkeypatch.setattr(
        vision_client,
        'resolve_provider_request_credentials',
        lambda _cfg: SimpleNamespace(base_url='http://127.0.0.1:11434/v1', headers={'Authorization': 'Bearer local'}),
    )

    seen_urls = []

    def fake_request(**kwargs):
        seen_urls.append(kwargs['url'])
        body = json.dumps({
            'choices': [{
                'message': {
                    'tool_calls': [{
                        'type': 'function',
                        'function': {
                            'name': 'desktop_step',
                            'arguments': json.dumps({'kind': 'done', 'summary': 'local model verified'}),
                        },
                    }],
                },
            }],
        })
        return CurlResponse(body=body, status_code=200)

    monkeypatch.setattr(client._transport, 'request', fake_request)
    decision = client.decide(prompt_text='check', images=[('shot', 'image/jpeg', 'AAAA')])
    assert decision.kind == 'done' and decision.summary == 'local model verified'
    assert seen_urls == ['http://127.0.0.1:11434/v1/chat/completions']
    assert client.last_call_metrics['transport_kind'] == 'http_chat'


def test_deepseek_flash_chat_completions_disables_thinking_and_auto_selects(monkeypatch):
    from src.computer_use.fast_actor import runtime as fast_runtime

    ds_cfg = {
        'type': 'deepseek',
        'model': 'deepseek-flash',
        'models': ['deepseek-flash', 'deepseek-v4-pro'],
        'authMode': 'oauth',
        'baseUrl': 'https://api.deepseek.com',
        'features': {
            'responses_api': {'supported': False},
            'thinking': {'supported': True, 'values': ['enabled', 'disabled'], 'transport': 'chat_completions'},
        },
    }
    assert uses_chat_completions_api(ds_cfg) is True
    assert chat_completions_thinking_disabled(ds_cfg) is True
    assert chat_completions_thinking_disabled({'type': 'openai_chat'}) is False

    cfg = FastActorConfig(provider_id='MyDeepSeek', model='deepseek-flash', use_websocket=False)
    client = vision_client.OpenAIResponsesFastVisionClient(cfg, provider_config=ds_cfg)
    monkeypatch.setattr(
        vision_client,
        'resolve_provider_request_credentials',
        lambda _cfg: SimpleNamespace(base_url='https://api.deepseek.com', headers={'Authorization': 'Bearer tok'}),
    )
    sent_payloads = []

    def fake_request(**kwargs):
        sent_payloads.append(json.loads(kwargs['body'].decode('utf-8')))
        body = json.dumps({
            'choices': [{
                'message': {
                    'tool_calls': [{
                        'type': 'function',
                        'function': {
                            'name': 'desktop_step',
                            'arguments': json.dumps({'kind': 'done', 'summary': 'sub-second flash ok'}),
                        },
                    }],
                },
            }],
        })
        return CurlResponse(body=body, status_code=200)

    monkeypatch.setattr(client._transport, 'request', fake_request)
    decision = client.decide(prompt_text='check', images=[('shot', 'image/jpeg', 'AAAA')])
    assert decision.kind == 'done'
    assert sent_payloads[0]['thinking'] == {'type': 'disabled'}
    assert sent_payloads[0]['model'] == 'deepseek-flash'

    monkeypatch.setattr(
        fast_runtime.ConfigLoader,
        'get_all_providers',
        lambda self: {'GPT_GSL': {'type': 'openai', 'model': 'gpt-6.1-terra'}, 'MyDeepSeek': ds_cfg},
    )
    assert fast_runtime.resolve_default_fast_vision() == ('MyDeepSeek', 'deepseek-flash')

    monkeypatch.setattr(
        fast_runtime.ConfigLoader,
        'get_all_providers',
        lambda self: {'GPT_GSL': {'type': 'openai', 'model': 'gpt-6.1-terra'}},
    )
    assert fast_runtime.resolve_default_fast_vision() == (
        fast_runtime.DEFAULT_FAST_PROVIDER,
        fast_runtime.DEFAULT_FAST_MODEL,
    )


def test_diagnose_desktop_environment_never_exposes_secrets(monkeypatch):
    from src.computer_use import diagnostics

    monkeypatch.setattr(
        diagnostics.ConfigLoader,
        'get_provider_config',
        lambda self, pid: {'type': 'openai', 'authMode': 'api_key', 'apiKey': 'sk-super-secret-value'},
    )
    report = diagnose_desktop_environment(provider_id='GPT_GSL')
    assert 'sk-super-secret-value' not in json.dumps(report)
    assert set(('platform', 'hud_overlay', 'local_vision', 'input_desktop', 'vision_provider', 'ready')) <= set(report)
