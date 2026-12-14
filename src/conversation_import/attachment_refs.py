"""Parse declared media/attachment fields; ordinary URLs in prose aren't files."""
from pathlib import PurePosixPath
import re

from .attachments import AttachmentRef


def chatgpt_references(raw: dict) -> tuple[AttachmentRef, ...]:
    refs = {}

    def add(value, name='', mime='application/octet-stream', message_id=''):
        if not isinstance(value, str) or not value:
            raise ValueError('ChatGPT 附件引用缺失')
        previous = refs.get(value)
        if previous is None or name:
            refs[value] = AttachmentRef(value, name or value.rsplit('/', 1)[-1][:120] or 'attachment',
                                        'application/octet-stream' if mime is None else mime, message_id)

    def walk(value, message_id):
        if isinstance(value, list):
            for item in value:
                walk(item, message_id)
        elif isinstance(value, dict):
            for field in ('asset_pointer', 'thumbnail_asset_pointer', 'audio_asset_pointer', 'video_asset_pointer'):
                if value.get(field):
                    pointer = value[field]
                    if (field in ('audio_asset_pointer', 'video_asset_pointer') and isinstance(pointer, dict)
                            and pointer.get('content_type') == field and isinstance(pointer.get('asset_pointer'), str)):
                        # Realtime voice wraps the actual pointer in a typed media object.
                        # The recursive walk below reads that object's asset_pointer.
                        continue
                    add(value[field], value.get('name', ''), value.get('mime_type', 'application/octet-stream'), message_id)
            if value.get('type') in ('file', 'codex_sandbox_image') and value.get('sandbox_path'):
                add('sandbox:' + value['sandbox_path'], value.get('name', ''), value.get('mime_type', 'application/octet-stream'), message_id)
            if value.get('type') == 'file' and isinstance(value.get('file_id'), str):
                file_id = value['file_id']
                add(('sediment://' if file_id.startswith('file_') else 'file-service://') + file_id,
                    value.get('name', value.get('file_name', '')), value.get('mime_type', 'application/octet-stream'), message_id)
            elif value.get('type') == 'file' and isinstance(value.get('download_url'), str):
                add(value['download_url'], value.get('name', value.get('file_name', '')), value.get('mime_type', 'application/octet-stream'), message_id)
            if isinstance(value.get('result'), str) and value['result'].startswith(('file-service://', 'sediment://', 'data:image/')):
                add(value['result'], value.get('name', ''), message_id=message_id)
            for item in value.values():
                if isinstance(item, (dict, list)):
                    walk(item, message_id)

    for node in raw.get('mapping', {}).values():
        message = node.get('message')
        if not isinstance(message, dict):
            continue
        identity = message['id']
        walk(message, identity)
        metadata = message.get('metadata')
        if metadata is None:
            metadata = {}
        if not isinstance(metadata, dict):
            raise ValueError('ChatGPT message metadata must be an object')
        files = metadata.get('attachments')
        if files is None:
            files = []
        if not isinstance(files, list):
            raise ValueError('ChatGPT attachment metadata must be an array')
        for file in files:
            if not isinstance(file, dict):
                raise ValueError('ChatGPT attachment metadata is invalid')
            file_id = file.get('id', file.get('file_id'))
            if not isinstance(file_id, str) or not file_id:
                raise ValueError('ChatGPT 附件缺少文件 ID，无法保证复制完整')
            pointer = ('sediment://' if file_id.startswith('file_') else 'file-service://') + file_id
            add(pointer, file.get('name', file.get('filename', '')), file.get('mime_type', file.get('mimeType', 'application/octet-stream')), identity)
        parts = message['content'].get('parts')
        if parts is None:
            parts = []
        if not isinstance(parts, list):
            raise ValueError('ChatGPT content parts must be an array')
        for text in parts:
            if isinstance(text, str):
                for match in re.finditer(r'\]\((?:<)?(sandbox:/[^)\n>]+)(?:>)?\)', text):
                    value = match[1]
                    add(value, PurePosixPath(value).name, message_id=identity)
    return tuple(refs.values())


def declared_references(raw: dict) -> tuple[AttachmentRef, ...]:
    refs = {}

    def add(ref, name, mime):
        if not isinstance(ref, str) or not ref:
            raise ValueError('附件没有可读取的原始文件引用')
        refs[ref] = AttachmentRef(ref, name or 'attachment', mime or 'application/octet-stream')

    def walk(value):
        if isinstance(value, list):
            for item in value:
                walk(item)
        elif isinstance(value, dict):
            if value.get('type') == 'resource' and isinstance(value.get('resource'), dict):
                resource = value['resource']
                if resource.get('kind') != 'url':
                    add(resource.get('uri'), resource.get('name'), resource.get('mime'))
            if value.get('type') in ('image', 'document') and isinstance(value.get('source'), dict):
                source = value['source']
                if source.get('type') == 'base64':
                    add('data:' + source['media_type'] + ';base64,' + source['data'], value.get('name'), source['media_type'])
                else:
                    add(source.get('url'), value.get('name'), source.get('media_type'))
            if value.get('type') in ('input_image', 'image_url'):
                url = value.get('image_url')
                add(url.get('url') if isinstance(url, dict) else url, value.get('name'), value.get('mime_type'))
            if value.get('type') in ('input_audio', 'input_video'):
                raise ValueError('此来源的音视频附件结构尚未支持，不能只导入引用')
            fields = ('attachments', 'files') if 'sender' in value and 'uuid' in value else ('attachments',)
            for field in fields:
                if field in value and isinstance(value[field], list):
                    for file in value[field]:
                        if not isinstance(file, dict):
                            raise ValueError('附件列表格式不受支持，不能静默忽略')
                        add(file.get('path', file.get('file_path', file.get('url'))), file.get('name', file.get('file_name')), file.get('mime_type'))
            for item in value.values():
                if isinstance(item, (dict, list)):
                    walk(item)
    walk(raw)
    return tuple(refs.values())
