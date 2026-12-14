"""Full native ChatGPT Chat conversations via the App's logged-in request SDK."""
from dataclasses import replace

from .chatgpt import parse_conversation
from .chatgpt_desktop_connection import open_app_session
from .attachments import attach, MAX_SELECTION_BYTES
from .chatgpt_attachments import download_attachment


class ChatGptDesktopSource:
    def __init__(self, session_factory=open_app_session):
        self.session_factory = session_factory

    def list_conversations(self) -> list[dict]:
        result, seen = [], set()
        with self.session_factory() as app:
            for archived in (False, True):
                offset, expected_total = 0, None
                while True:
                    page = app.get('list', offset=offset, archived=archived)
                    rows, total = page.get('items'), page.get('total')
                    if not isinstance(rows, list) or type(total) is not int or total < 0:
                        raise ValueError('ChatGPT 会话列表缺少可靠的分页信息，未返回不完整列表')
                    # The native endpoint reports a lower bound (offset + limit + 1)
                    # while more pages exist, and the exact count on the last page.
                    if expected_total is not None and total < expected_total:
                        raise RuntimeError('ChatGPT 会话列表在读取期间变化，请刷新重试')
                    expected_total = total
                    if offset + len(rows) > total or (not rows and offset < total):
                        raise ValueError('ChatGPT 会话列表分页不完整')
                    for row in rows:
                        if not isinstance(row, dict) or not isinstance(row.get('id'), str) or not isinstance(row.get('title'), str):
                            raise ValueError('ChatGPT 会话列表格式变化，需要更新适配器')
                        if row['id'] in seen:
                            raise RuntimeError('ChatGPT 会话列表出现重复分页，请刷新重试')
                        seen.add(row['id'])
                        result.append({'id': row['id'], 'title': row['title'], 'archived': archived,
                                       'available': True, 'reason': '', 'updated_at': row.get('update_time')})
                    offset += len(rows)
                    if offset == total:
                        break
                    if offset >= 10000:
                        raise ValueError('ChatGPT 会话超过单次 10000 条读取上限；未返回截断列表')
        return result

    def read(self, identity: str):
        with self.session_factory() as app:
            raw = app.get('read', identity=identity)
            conversation = parse_conversation(raw)
            if conversation.conversation_id != identity:
                raise ValueError('ChatGPT 返回了另一条会话，已拒绝导入')
            attachments, total = [], 0
            for ref in conversation.attachment_refs:
                asset = download_attachment(app, identity, ref)
                total += len(asset.data)
                if total > MAX_SELECTION_BYTES:
                    raise ValueError('ChatGPT 会话附件超过 128 MiB，未执行部分导入')
                attachments.append(asset)
            conversation = attach(conversation, attachments)
        return replace(conversation, scope='native_chatgpt_full_mapping_all_branches')
