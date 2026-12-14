"""Complete server message chains and regeneration records from DoubaoWork."""
from dataclasses import replace
import json

from src.memory_contracts import digest, encode
from .contracts import MAX_IMPORT_BYTES, snapshot
from .doubaowork_connection import decimal, open_app_session
from .doubaowork_attachments import copy_attachments
from .attachments import attach


def conversation_info(data, identity):
    info = data.get('conversation_info')
    if not isinstance(info, dict) or info.get('conversation_id') != identity:
        raise ValueError('DouBaoWork 返回了不匹配的会话')
    if not isinstance(info.get('name'), str) or not info['name'].strip():
        raise ValueError('DouBaoWork 会话缺少标题')
    for key in ('latest_index', 'update_time'):
        if not isinstance(info.get(key), (str, int)) or isinstance(info[key], bool):
            raise ValueError('DouBaoWork 会话缺少版本信息')
    return info


def parse_snapshot(raw):
    identity = decimal(raw.get('conversation_id'), 'conversation id')
    info = conversation_info(raw.get('info', {}), identity)
    pages = raw.get('message_pages')
    if (not isinstance(pages, list) or not pages or not isinstance(pages[-1], dict)
            or pages[-1].get('has_more') is not False):
        raise ValueError('DouBaoWork 消息分页未完成')
    messages, main_ids, previous_cursor = {}, set(), 2**53-1
    for page_index, page in enumerate(pages):
        validate_page(page, identity, previous_cursor)
        if page_index < len(pages)-1 and page['has_more'] is not True:
            raise ValueError('DouBaoWork 消息分页顺序错误')
        indices = []
        for message in page['messages']:
            validate_message(message, identity)
            mid = message['message_id']
            if mid in main_ids:
                raise ValueError('DouBaoWork 消息分页重复，停止导入')
            main_ids.add(mid)
            index = int(message['index_in_conv'])
            if index >= previous_cursor:
                raise ValueError('DouBaoWork 消息分页游标未前进')
            indices.append(index)
            if mid in messages and messages[mid] != message:
                raise ValueError('DouBaoWork 消息在读取期间变化')
            messages[mid] = message
        for mid, message in page['regen_messages'].items():
            validate_message(message, identity)
            if mid != message['message_id'] or (mid in messages and messages[mid] != message):
                raise ValueError('DouBaoWork 重新生成记录冲突')
            messages[mid] = message
        if page['has_more']:
            if not indices:
                raise ValueError('DouBaoWork 消息分页为空但未结束')
            previous_cursor = min(indices)
    branches = 1
    for message in messages.values():
        groups = message.get('regen_msg_list', [])
        if not isinstance(groups, list):
            raise ValueError('DouBaoWork 重新生成分支格式错误')
        branches += max(0, len(groups)-1)
        for group in groups:
            if not isinstance(group, dict) or not isinstance(group.get('msg_id_list'), list):
                raise ValueError('DouBaoWork 重新生成分支缺少消息列表')
            if any(decimal(mid, 'regeneration message id') not in messages for mid in group['msg_id_list']):
                raise ValueError('DouBaoWork 重新生成分支不完整')
    ordered = sorted(messages.values(), key=lambda m: (int(m['index_in_conv']), m['message_id']))
    records = [{'message_id': m['message_id'], 'mapping_id': m['message_id'],
                'role': {1: 'user', 2: 'assistant'}[m['user_type']], 'message': m} for m in ordered]
    return snapshot('doubaowork', identity, info['name'], raw, records, branches=branches,
                    non_text=sum(any(k not in ('text_block', 'pc_event_block') for b in m['content_block']
                                     for k in b['content']) for m in ordered),
                    scope='native_doubaowork_server_message_chain_and_regenerations')


def validate_page(page, identity, cursor):
    if (not isinstance(page, dict) or type(page.get('has_more')) is not bool
            or not isinstance(page.get('messages'), list) or not isinstance(page.get('regen_messages'), dict)):
        raise ValueError('DouBaoWork 消息结构不受支持')
    for message in page['messages']:
        validate_message(message, identity)
        if int(message['index_in_conv']) >= cursor:
            raise ValueError('DouBaoWork 消息分页游标未前进')
    for message in page['regen_messages'].values():
        validate_message(message, identity)
    if page['has_more'] and not page['messages']:
        raise ValueError('DouBaoWork 消息分页为空但未结束')


def validate_message(message, identity):
    if not isinstance(message, dict) or message.get('conversation_id') != identity:
        raise ValueError('DouBaoWork 消息来源不匹配')
    decimal(message.get('message_id'), 'message id')
    decimal(message.get('index_in_conv'), 'message index')
    if type(message.get('user_type')) is not int or message['user_type'] not in (1, 2):
        raise ValueError('DouBaoWork 消息角色尚未支持')
    content_type = message.get('content_type')
    if type(content_type) is not int or content_type not in (1, 9999):
        raise ValueError('此 DouBaoWork 消息正文版本尚未适配，未执行部分导入')
    if content_type == 1:
        content = message.get('content')
        if not isinstance(content, str):
            raise ValueError('DouBaoWork 文本消息缺少原文')
        text = json.loads(content)
        if not isinstance(text, dict) or set(text) != {'text'} or not isinstance(text['text'], str):
            raise ValueError('DouBaoWork 文本消息结构尚未适配')
    if not isinstance(message.get('ext'), dict) or not isinstance(message.get('content_block'), list):
        raise ValueError('DouBaoWork 消息正文结构不受支持')
    if message['ext'].get('need_lazy_load') in (True, 1, '1', 'true'):
        raise ValueError('DouBaoWork 返回了尚未加载的消息正文，未执行部分导入')
    if message['ext'].get('is_finish') in ('0', False):
        raise ValueError('DouBaoWork 会话仍在生成，请结束后再导入')
    for block in message['content_block']:
        if not isinstance(block, dict) or not isinstance(block.get('content'), dict):
            raise ValueError('DouBaoWork 内容块格式错误')
        # Native user text blocks default is_finish to false even for sent messages.
        if message['user_type'] == 2 and block.get('is_finish') is False:
            raise ValueError('DouBaoWork 内容块仍在生成')


class DoubaoWorkSource:
    def __init__(self, session_factory=open_app_session):
        self.session_factory = session_factory

    def list_conversations(self):
        rows, seen = [], set()
        with self.session_factory() as app:
            for archived in (False, True):
                cursor, pin, states = '0', 0, set()
                while True:
                    if (cursor, pin) in states:
                        raise ValueError('DouBaoWork 会话列表分页未前进')
                    states.add((cursor, pin))
                    page = app.get('list', cursor=cursor, pin=pin, archived=archived)
                    if not isinstance(page.get('cells'), list) or type(page.get('has_more')) is not bool:
                        raise ValueError('DouBaoWork 会话列表分页信息不完整')
                    for cell in page['cells']:
                        item = cell.get('conversation') if isinstance(cell, dict) else None
                        if not isinstance(item, dict) or not isinstance(item.get('name'), str) or not item['name'].strip():
                            raise ValueError('DouBaoWork 会话列表格式不受支持')
                        identity = decimal(item.get('conversation_id'), 'conversation id')
                        if identity in seen:
                            raise ValueError('DouBaoWork 会话列表分页重复，请刷新重试')
                        seen.add(identity)
                        rows.append({'id': identity, 'title': item['name'], 'archived': archived,
                                     'available': True, 'reason': ''})
                    if not page['has_more']:
                        break
                    if len(rows) >= 10000 or not page['cells']:
                        raise ValueError('DouBaoWork 列表未完整读取，请减少来源规模后重试')
                    cursor = decimal(page.get('next_conv_version'), 'list cursor', allow_zero=True)
                    pin = page.get('extra', {}).get('pc_pin_query_type')
                    if type(pin) is not int or pin not in (0, 1):
                        raise ValueError('DouBaoWork 会话列表缺少置顶分页状态')
        return rows

    def read(self, identity):
        decimal(identity, 'conversation id')
        with self.session_factory() as app:
            info_raw = app.get('info', identity=identity)
            info = conversation_info(info_raw, identity)
            pages, cursor, size = [], str(2**53-1), 0
            while True:
                page = app.get('messages', identity=identity, cursor=cursor)
                validate_page(page, identity, int(cursor))
                size += len(encode(page).encode('utf-8'))
                if size > MAX_IMPORT_BYTES:
                    raise ValueError('DouBaoWork 会话超过 32 MiB，未截断导入')
                pages.append(page)
                raw = {'provider': 'doubaowork', 'conversation_id': identity, 'info': info_raw, 'message_pages': pages}
                if page.get('has_more') is False:
                    item = parse_snapshot(raw)
                    break
                next_cursor = min(int(m['index_in_conv']) for m in page['messages'])
                if next_cursor >= int(cursor):
                    raise ValueError('DouBaoWork 消息分页未前进')
                cursor = str(next_cursor)
            refs, assets = copy_attachments(item)
            item = attach(replace(item, attachment_refs=refs), assets)
            # Native info contains fresh request IDs and expiring avatar URLs on every read.
            # Keep that response as evidence, but identify a memory version by source content.
            fingerprint = digest({'provider': item.provider, 'conversation_id': identity,
                                  'title': item.title, 'records': item.records,
                                  'attachments': [a.metadata() for a in item.attachments]})
            item = replace(item, fingerprint=fingerprint,
                           source_id=digest([item.provider, identity, fingerprint]))
            after = conversation_info(app.get('info', identity=identity), identity)
            if any(after[key] != info[key] for key in ('latest_index', 'update_time')):
                raise RuntimeError('DouBaoWork 会话在读取期间变化，请重新预览')
            return item
