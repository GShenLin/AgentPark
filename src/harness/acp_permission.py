"""ACP permission negotiation supporting single-shot and persistent grant options."""
import inspect
import json
import time

from src.harness.contracts import HarnessDetachRequested
from src.runtime_cancellation import raise_if_cancel_requested
from src.user_interaction_notice import interaction_notice
from src.user_interaction_store import close_pending_interaction, create_node_interaction, read_interaction_request

_KIND_LABELS = {
    'allow_once': '允许本次',
    'allow_always': '总是允许',
    'reject_once': '拒绝本次',
    'reject_always': '总是拒绝',
}


def _call_decide(decide, call: dict, offered: list[dict]):
    try:
        sig = inspect.signature(decide)
        params = list(sig.parameters.values())
        accepts_two = len(params) >= 2 or any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
    except (TypeError, ValueError):
        accepts_two = False
    if accepts_two:
        return decide(call, offered)
    return decide(call)


def _option_label(option: dict) -> str:
    base = _KIND_LABELS.get(option['kind'], option['kind'])
    name = str(option.get('name') or '').strip()
    if name and name != base:
        return f'{base}（{name}）'
    return base


def _extract_permission_call(params: dict, *, protocol_version: int) -> dict:
    if protocol_version >= 2:
        subject = params.get('subject')
        if isinstance(subject, dict):
            subject_type = subject.get('type')
            if subject_type == 'tool_call' and isinstance(subject.get('toolCall'), dict):
                call = dict(subject['toolCall'])
                if isinstance(params.get('title'), str) and params['title'] and not call.get('title'):
                    call['title'] = params['title']
                if isinstance(params.get('description'), str) and params['description'] and not call.get('description'):
                    call['description'] = params['description']
                return call
            if subject_type == 'command':
                call = {
                    'toolCallId': str(subject.get('toolCallId') or subject.get('terminalId') or 'command'),
                    'title': str(params.get('title') or 'Command permission'),
                    'command': subject.get('command'),
                    'cwd': subject.get('cwd'),
                }
                if isinstance(params.get('description'), str) and params['description']:
                    call['description'] = params['description']
                if subject.get('terminalId'):
                    call['terminalId'] = subject['terminalId']
                return call
        if isinstance(params.get('toolCall'), dict):
            return dict(params['toolCall'])
        title = params.get('title')
        if not isinstance(title, str) or not title.strip():
            raise ValueError('ACP v2 permission requires a title.')
        call = {'toolCallId': '', 'title': title.strip()}
        if isinstance(params.get('description'), str) and params['description']:
            call['description'] = params['description']
        if subject is not None:
            call['subject'] = subject
        return call

    call = params.get('toolCall')
    if not isinstance(call, dict) or not isinstance(call.get('toolCallId'), str) or not call['toolCallId']:
        raise ValueError('ACP permission requires a tool call ID.')
    return call


def permission_outcome(params, decide, *, protocol_version: int = 1):
    call = _extract_permission_call(params, protocol_version=protocol_version)
    options = params.get('options')
    if not isinstance(options, list) or not options:
        raise ValueError('ACP permission requires options.')
    known_kinds = ('allow_once', 'reject_once', 'allow_always', 'reject_always')
    once, by_kind, by_id, offered = {}, {}, {}, []
    for option in options:
        if not isinstance(option, dict):
            raise ValueError('Invalid ACP permission option.')
        key, kind = option.get('optionId'), option.get('kind')
        valid_kind = (
            (isinstance(kind, str) and bool(kind))
            if protocol_version >= 2
            else kind in known_kinds
        )
        if not isinstance(key, str) or not key or key in by_id or not valid_kind:
            raise ValueError('Invalid or duplicate ACP permission option.')
        by_id[key] = kind
        by_kind.setdefault(kind, key)
        offered.append({'optionId': key, 'kind': kind, 'name': str(option.get('name') or '')})
        if kind in ('allow_once', 'reject_once'):
            if kind in once:
                raise ValueError('Ambiguous ACP one-time permission option.')
            once[kind] = key
    should_ask = ('allow_once' in once) or (protocol_version >= 2 and bool(offered))
    decision = _call_decide(decide, call, offered) if should_ask else 'reject_once'
    if decision is None:
        return {'outcome': 'cancelled'}
    if isinstance(decision, dict):
        option_id = decision.get('optionId')
        if isinstance(option_id, str) and option_id in by_id:
            return {'outcome': 'selected', 'optionId': option_id}
        raise ValueError(f'Unknown ACP permission optionId: {option_id!r}')
    if isinstance(decision, str):
        if decision in by_kind:
            return {'outcome': 'selected', 'optionId': by_kind[decision]}
        if decision in by_id:
            return {'outcome': 'selected', 'optionId': decision}
        if decision == 'reject_once' and 'reject_once' not in by_kind:
            return {'outcome': 'cancelled'}
    raise ValueError(f'Invalid ACP permission decision: {decision!r}')


class NodePermission:
    timeout = 300

    def __init__(self, request, events, alive, detach_source=None, check_transport=None):
        self.request, self.events, self.alive = request, events, alive
        self.detach_source, self.check_transport = detach_source, check_transport

    def __call__(self, call, interrupted, options=None):
        req = self.request
        details = dict(call)
        call_id = str(call.get('toolCallId') or '')
        if call_id and call_id in self.events.started:
            active = self.events.tools[call_id]
            details.setdefault('name', active['name'])
            if details.get('rawInput') is None:
                details['rawInput'] = active['arguments']
        fields = []
        if isinstance(options, list) and options:
            default_id = next((o['optionId'] for o in options if o.get('kind') == 'allow_once'), options[0]['optionId'])
            fields = [{
                'id': 'decision',
                'type': 'select',
                'label': '授权选择',
                'required': False,
                'default': default_id,
                'options': [{'value': o['optionId'], 'label': _option_label(o), 'disabled': False} for o in options],
            }]
        workspace_label = (
            f'{req.remote_working_path}（远程：{req.remote_worker_id}）'
            if getattr(req, 'remote_enabled', False)
            else req.cwd
        )
        schema = {'kind': 'acp_permission', 'title': 'ACP 工具审批', 'fields': fields,
                  'confirm_label': '确认授权', 'cancel_label': '拒绝',
                  'description': f'目标：{req.acp_config[0]}\n工作目录：{workspace_label}\n'
                                 f'本次工具请求：\n{json.dumps(details, ensure_ascii=False, indent=2)}'}
        item = create_node_interaction(schema=schema, timeout_sec=self.timeout, graph_id=req.graph_id,
                                       node_id=req.node_instance_id, node_name=req.node_instance_id)
        deadline = time.monotonic() + self.timeout
        try:
            self.events.emit(interaction_notice(item, 'user_interaction_created'))
            while True:
                if self.detach_source is not None and self.detach_source.is_set():
                    raise HarnessDetachRequested('Control-plane detach requested while waiting for tool permission.')
                raise_if_cancel_requested(req.cancel_source)
                if self.check_transport is not None:
                    self.check_transport()
                if not self.alive():
                    raise RuntimeError('ACP runtime exited while waiting for tool permission.')
                if interrupted():
                    return None
                item = read_interaction_request(item['id'])
                if time.monotonic() >= deadline:
                    item = close_pending_interaction(item['id'], 'ACP permission timed out.', status='expired')
                    return None
                if item['status'] != 'pending':
                    if item['status'] != 'submitted':
                        return 'reject_once'
                    resp = item.get('response')
                    values = resp.get('values') if isinstance(resp, dict) else None
                    chosen = values.get('decision') if isinstance(values, dict) else None
                    if isinstance(chosen, str) and chosen:
                        return {'optionId': chosen}
                    return 'allow_once'
                time.sleep(0.15)
        finally:
            if item['status'] == 'pending':
                item = close_pending_interaction(item['id'], 'ACP permission is no longer pending.')
            self.events.emit(interaction_notice(item, 'user_interaction_' + item['status']))
