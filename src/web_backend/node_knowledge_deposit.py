"""Read committed conversation snapshots and deposit only unmarked messages."""
import hashlib
import json
from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from src.knowledge.application_sources import ApplicationSources
from src.knowledge.deposit_marker import ensure_epoch, read_epoch
from src.message_protocol import envelope_text
from src.node_storage.node_memory_conversation import read_conversation
from src.node_storage.node_memory_transaction import run_memory_transaction

DIALOGUE = {'user', 'human', 'assistant', 'agent', 'assistant_progress'}


class DepositRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    library_id: str = Field(min_length=1)
    epoch: str = Field(min_length=32, max_length=32)
    revision: str = Field(min_length=64, max_length=64)
    title: str = Field(min_length=1, max_length=240)
    scope: Literal['all', 'latest', 'selected', 'time'] = 'all'
    turn_ids: list[str] = Field(default_factory=list, max_length=2000)
    since: str | None = None
    until: str | None = None
    attach: bool = False

    @model_validator(mode='after')
    def range_valid(self):
        if not self.title.strip():
            raise ValueError('标题不能为空')
        if self.scope == 'selected' and not self.turn_ids:
            raise ValueError('请选择对话')
        if self.scope == 'time':
            if not self.since or not self.until:
                raise ValueError('请选择开始和结束时间')
            if datetime.fromisoformat(self.since).timestamp() > datetime.fromisoformat(self.until).timestamp():
                raise ValueError('开始时间不能晚于结束时间')
        return self


def read_turns(directory: Path, *, running: bool) -> tuple[list[dict], str]:
    turns, current, seen = [], None, set()
    # Reuse the chat projection: archived turns, message order and lazy omission of
    # tool/metadata bodies follow the same source contract as the conversation UI.
    records = read_conversation(str(directory / 'memory.md'), str(directory / 'messages.jsonl'), running=running)
    for projected in records:
        if projected['role'] not in DIALOGUE:
            continue
        record = {key: value for key, value in projected.items() if key != 'turn_summary'}
        if record['id'] in seen:
            raise ValueError(f"聊天记录中出现重复消息 ID：{record['id']}")
        seen.add(record['id'])
        if current is None or record['role'] in {'user', 'human'}:
            current = {'id': record['id'], 'created_at': record['created_at'], 'records': []}
            turns.append(current)
        current['records'].append(record)
    for index, turn in enumerate(turns):
        turn['complete'] = not (running and index == len(turns) - 1) and any(
            item['role'] in {'assistant', 'agent'} for item in turn['records'])
    revision = hashlib.sha256(json.dumps(turns, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    return turns, revision


class NodeKnowledgeDeposit:
    def __init__(self, workspace: Path, directory: Path, graph_id: str, node_id: str, session_id: str = 'default'):
        self.sources = ApplicationSources(workspace)
        self.directory, self.graph_id, self.node_id = directory, graph_id, node_id
        self.session_id = session_id

    def transaction(self, operation):
        return run_memory_transaction(str(self.directory / 'memory.md'), str(self.directory / 'messages.jsonl'), operation)

    def preview(self, library_id: str, *, running: bool):
        def read():
            epoch = ensure_epoch(self.directory)
            turns, revision = read_turns(self.directory, running=running)
            receipts = self.sources.receipts(epoch, library_id) if library_id else {}
            summaries = [{
                'id': turn['id'], 'created_at': turn['created_at'], 'complete': turn['complete'],
                'text': envelope_text(turn['records'][0])[:500],
                'message_count': len(turn['records']),
                'new_messages': sum(record['id'] not in receipts for record in turn['records']),
                'entries': list(dict.fromkeys(receipts[record['id']] for record in turn['records'] if record['id'] in receipts)),
            } for turn in turns]
            return {'epoch': epoch, 'revision': revision, 'turns': summaries,
                    'marked_messages': len(receipts),
                    'new_messages': sum(t['new_messages'] for t in summaries if t['complete'])}
        return self.transaction(read)

    def save(self, command: DepositRequest, *, running: bool):
        def commit():
            if read_epoch(self.directory) != command.epoch:
                raise RuntimeError('智能体记忆已清理或更换，请重新加载沉淀范围')
            turns, revision = read_turns(self.directory, running=running)
            if revision != command.revision:
                raise RuntimeError('聊天内容已变化，请刷新预览后再沉淀')
            selected = [turn for turn in turns if turn['complete']]
            if command.scope == 'latest':
                selected = selected[-1:]
            elif command.scope == 'selected':
                ids = set(command.turn_ids)
                if not ids.issubset({turn['id'] for turn in selected}):
                    raise ValueError('选择包含不存在或尚未完成的对话')
                selected = [turn for turn in selected if turn['id'] in ids]
            elif command.scope == 'time':
                start, end = datetime.fromisoformat(command.since), datetime.fromisoformat(command.until)
                selected = [turn for turn in selected if start.timestamp() <=
                            datetime.fromisoformat(turn['created_at']).timestamp() <= end.timestamp()]
            return self._save_turns(command.library_id, command.epoch, command.title.strip(), selected)
        return self.transaction(commit)

    def save_completed(self, library_id: str, title: str, *, running: bool):
        def commit():
            turns, _ = read_turns(self.directory, running=running)
            return self._save_turns(library_id, ensure_epoch(self.directory), title,
                                    [turn for turn in turns if turn['complete']])
        return self.transaction(commit)

    def _save_turns(self, library_id, epoch, title, turns):
        records = [record for turn in turns for record in turn['records']]
        return self.sources.save(library_id, epoch, title, records, {
            'graph_id': self.graph_id, 'node_id': self.node_id, 'session_id': self.session_id,
            'turn_ids': [turn['id'] for turn in turns],
        })
