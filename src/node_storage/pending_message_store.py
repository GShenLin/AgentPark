"""Durable waiting messages; live execution and diagnostics remain in memory.

The runtime store calls this boundary under its per-node lock, before publishing
queue changes or acknowledging admission. The file follows its node directory.
"""
from __future__ import annotations

import json
from pathlib import Path

from src.file_transaction import atomic_write_text


PENDING_MESSAGES_FILENAME = "pending_messages.json"


class PendingMessageStoreError(RuntimeError):
    pass


class PendingMessageStore:
    @staticmethod
    def path(config_path: str) -> Path:
        return Path(config_path).with_name(PENDING_MESSAGES_FILENAME)

    def read(self, config_path: str) -> list[dict]:
        path = self.path(config_path)
        try:
            with path.open(encoding="utf-8") as stream:
                document = json.load(stream)
        except FileNotFoundError:
            return []
        except (OSError, ValueError) as exc:
            raise PendingMessageStoreError(f"无法读取待发送消息：{path}: {exc}") from exc
        if (not isinstance(document, dict) or type(document.get("schema_version")) is not int
                or document["schema_version"] != 1 or not isinstance(document.get("pending"), list)
                or any(not isinstance(item, dict) for item in document["pending"])):
            raise PendingMessageStoreError(f"待发送消息文件格式错误：{path}")
        return document["pending"]

    def write(self, config_path: str, pending: list[dict]) -> None:
        path = self.path(config_path)
        document = {"schema_version": 1, "pending": pending}
        try:
            atomic_write_text(str(path), json.dumps(document, ensure_ascii=False) + "\n", durable=True)
        except (OSError, ValueError, TypeError) as exc:
            raise PendingMessageStoreError(f"无法保存待发送消息：{path}: {exc}") from exc


pending_message_store = PendingMessageStore()
