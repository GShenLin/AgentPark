"""Copy explicitly delivered DoubaoWork files, never arbitrary tool-access paths."""
import mimetypes
from pathlib import Path

from .attachments import AttachmentRef, MAX_SELECTION_BYTES, local_attachment


# These are message media fields in the native protocol, not tool-result fields.
REMOTE_MEDIA_BLOCKS = frozenset({
    'image_block', 'image_list_block', 'file_block', 'audio_block', 'video_block',
    'file_attachment_block', 'attachment_block',
    'artifact_block', 'creation_block', 'gen_image_block', 'rich_media_layout_block',
    'lyrics_to_songs_music_block',
})
NON_ATTACHMENT_BLOCKS = frozenset({
    'text_block', 'pc_event_block', 'thinking_block', 'elapsed_block',
    'cua_code_block', 'file_operation_block', 'search_query_result_block', 'link_block',
    'generic_tool_block', 'quick_reply_block',
})


def copy_attachments(conversation, root: Path | None = None):
    root = root if root is not None else Path.home() / 'DoubaoWork'
    refs, assets, total = [], {}, 0
    for record in conversation.records:
        for block in record['message']['content_block']:
            content = block['content']
            if REMOTE_MEDIA_BLOCKS.intersection(content):
                raise ValueError('此 DouBaoWork 会话含尚未适配的云端附件，未执行仅引用导入')
            unknown = set(content) - NON_ATTACHMENT_BLOCKS - {'local_file_block'}
            if unknown:
                raise ValueError('DouBaoWork 内容类型尚未适配，无法确认附件是否齐全：' + ', '.join(sorted(unknown)))
            if 'local_file_block' not in content:
                continue
            file = content['local_file_block']
            if (not isinstance(file, dict) or not isinstance(file.get('path'), str) or not file['path']
                    or not isinstance(file.get('name'), str) or not file['name']):
                raise ValueError('DouBaoWork 附件缺少本机文件位置或名称，未执行仅引用导入')
            ref = AttachmentRef(file['path'], file['name'],
                                mimetypes.guess_type(file['name'])[0] or 'application/octet-stream',
                                record['message_id'])
            refs.append(ref)
            if ref.reference in assets:
                continue
            asset = local_attachment(ref, root)
            total += len(asset.data)
            if total > MAX_SELECTION_BYTES:
                raise ValueError('DouBaoWork 会话附件合计超过 128 MiB，未执行部分导入')
            assets[ref.reference] = asset
    return tuple(refs), tuple(assets.values())
