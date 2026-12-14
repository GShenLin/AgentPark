"""Claude export reader; preserve each original message and attachment metadata."""
from .contracts import snapshot
from .local_sources import record
from .attachments import capture_declared


def parse_conversation(raw: object):
    if not isinstance(raw, dict) or not isinstance(raw.get('uuid'), str) or not raw['uuid']:
        raise ValueError('Claude conversation requires uuid')
    if not isinstance(raw.get('name'), str) or not raw['name'].strip():
        raise ValueError('Claude conversation requires name')
    messages = raw.get('chat_messages')
    if not isinstance(messages, list) or not messages:
        raise ValueError('Claude conversation requires the original chat_messages array')
    records, seen, non_text = [], set(), 0
    for message in messages:
        if not isinstance(message, dict) or not isinstance(message.get('uuid'), str) or not message['uuid']:
            raise ValueError('Claude message requires uuid')
        identity = message['uuid']
        if identity in seen:
            raise ValueError('Duplicate Claude message UUID')
        seen.add(identity)
        role = message.get('sender')
        if not isinstance(role, str) or not role:
            raise ValueError('Claude message requires sender')
        if 'text' not in message and 'content' not in message:
            raise ValueError('Claude message is missing content')
        non_text += bool(message.get('attachments') or message.get('files'))
        records.append(record(identity, role, message))
    return capture_declared(snapshot('claude', raw['uuid'], raw['name'], raw, records, non_text=non_text,
                    scope='all_messages_present_in_export'))
