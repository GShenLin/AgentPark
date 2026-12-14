"""A node-memory epoch scopes receipts; clearing memory retires that epoch."""
import json
import uuid
from pathlib import Path
from src.file_transaction import atomic_write_text

FILENAME = 'knowledge_deposits.json'


def read_epoch(node_directory: Path) -> str | None:
    path = node_directory / FILENAME
    if not path.exists():
        return None
    value = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(value, dict) or value.get('version') != 1:
        raise ValueError('知识沉淀标记格式错误')
    epoch = value.get('epoch')
    if not isinstance(epoch, str) or len(epoch) != 32 or any(c not in '0123456789abcdef' for c in epoch):
        raise ValueError('知识沉淀标记批次错误')
    return epoch


def ensure_epoch(node_directory: Path) -> str:
    epoch = read_epoch(node_directory)
    if epoch is None:
        epoch = uuid.uuid4().hex
        atomic_write_text(str(node_directory / FILENAME), json.dumps({'version': 1, 'epoch': epoch}))
    return epoch


def clear_marker(node_directory: Path):
    (node_directory / FILENAME).unlink(missing_ok=True)
