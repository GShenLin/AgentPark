import json
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError

from src.agent_groups.contracts import (
    CreateGroup,
    CreateGroupChat,
    GroupBounds,
    GroupConflict,
    GroupMember,
    GroupPermissionError,
    PublishMessage,
)
from src.agent_groups.membership import GroupMembership
from src.agent_groups.mentions import resolve_group_mentions
from src.agent_groups.messages import GroupMessages
from src.agent_groups.node_lifecycle import node_rename
from src.agent_groups.repository import GroupRepository
from src.web_backend.group_api import register_group_routes
from src.web_backend.request_access import has_owner_access


@pytest.fixture
def board_team(tmp_path):
    repo = GroupRepository(tmp_path)
    membership = GroupMembership(repo)
    group = membership.create(CreateGroup(
        name="Review Team",
        bounds=GroupBounds(x=0, y=0, width=900, height=500),
        members=[
            GroupMember(node_id="组长"),
            GroupMember(node_id="审查助手"),
            GroupMember(node_id="编写助手"),
            GroupMember(node_id="UI"),
            GroupMember(node_id="UI-2"),
            GroupMember(node_id="Code Reviewer"),
        ],
    ))
    return repo, membership, group


def delivered_targets(repo: GroupRepository, event: dict) -> set[str]:
    return {d["node_id"] for d in repo.pending_deliveries() if d["seq"] == event["seq"]}


def test_mention_resolution_handles_single_multi_everyone_and_boundaries():
    members = [
        ("Agent_1", "审查助手"),
        ("Agent_2", "编写助手"),
        ("UI", None),
        ("UI-2", None),
        ("Code Reviewer", None),
    ]
    assert resolve_group_mentions("@审查助手 帮我查看这次 PIE 的运行时数据", members).recipient_ids == ("Agent_1",)
    assert resolve_group_mentions("请@审查助手 和 ＠编写助手 一起核对", members).recipient_ids == ("Agent_1", "Agent_2")
    assert resolve_group_mentions("@审查助手 @审查助手 重复点名只算一次", members).recipient_ids == ("Agent_1",)
    assert resolve_group_mentions("@UI-2 检查一下", members).recipient_ids == ("UI-2",)
    assert resolve_group_mentions("@Code Reviewer please check", members).recipient_ids == ("Code Reviewer",)
    assert resolve_group_mentions("@EVERYONE 停止写入", members).broadcast is True
    assert resolve_group_mentions("@审查助手 和 @everyone 都要看", members).broadcast is True
    assert resolve_group_mentions("@所有人 同步进度", members).broadcast is True
    assert resolve_group_mentions("@全员 同步进度", members).broadcast is True
    # Plain text, emails, code decorators and partial prefixes are never treated as mentions.
    assert not resolve_group_mentions("请编写助手修复", members).has_mentions
    assert not resolve_group_mentions("联系 user@UI.com 或使用 @UI2 和 @click", members).has_mentions
    assert not resolve_group_mentions("@everyone_else 忽略", members).has_mentions


def test_colliding_display_names_fall_back_to_canonical_node_id():
    members = [("Agent_1", "助手"), ("Agent_2", "助手")]
    assert not resolve_group_mentions("@助手 帮我看看", members).has_mentions
    assert resolve_group_mentions("@Agent_2 帮我看看", members).recipient_ids == ("Agent_2",)


def test_board_group_at_mentions_override_default_leader_and_preserve_group_history(board_team):
    repo, _, group = board_team
    messages = GroupMessages(repo)

    # Default without @ still goes only to Leader.
    default_event = messages.publish(group.id, PublishMessage(text="请编写助手修复", request_id="r0"), None)
    assert delivered_targets(repo, default_event) == {"组长"}
    assert default_event["payload"]["recipient_id"] == "组长"

    # Single @mention wakes only that member even though Leader is configured.
    review_event = messages.publish(
        group.id,
        PublishMessage(text="@审查助手 帮我查看这次 PIE 的运行时数据", request_id="r1"),
        None,
    )
    assert delivered_targets(repo, review_event) == {"审查助手"}
    assert review_event["payload"]["recipient_id"] == "审查助手"
    assert "recipient_ids" not in review_event["payload"]

    # Multiple @mentions wake both mentioned members and nobody else.
    pair_event = messages.publish(
        group.id,
        PublishMessage(text="请 @审查助手 和 @编写助手 一起核对", request_id="r2"),
        None,
    )
    assert delivered_targets(repo, pair_event) == {"审查助手", "编写助手"}
    assert pair_event["payload"]["recipient_id"] is None
    assert pair_event["payload"]["recipient_ids"] == ["审查助手", "编写助手"]

    # @everyone wakes all group members.
    all_event = messages.publish(
        group.id,
        PublishMessage(text="@everyone 暂停改动", request_id="r3"),
        None,
    )
    assert delivered_targets(repo, all_event) == {m.node_id for m in group.members}
    assert all_event["payload"]["recipient_id"] is None

    # Shared update with @mention never wakes anyone.
    update_event = messages.publish(
        group.id,
        PublishMessage(text="@审查助手 记录一条状态", intent="update", request_id="r4"),
        None,
    )
    assert delivered_targets(repo, update_event) == set()

    # Non-mentioned member can still read user-authored group transcript for continuity,
    # while peer direct messages remain private to sender and recipient.
    peer_dm = messages.publish(
        group.id,
        PublishMessage(text="内部私聊", recipient_id="审查助手", request_id="peer-1"),
        "组长",
    )
    writer_seqs = {e["seq"] for e in repo.events(group.id, "编写助手")["events"]}
    assert review_event["seq"] in writer_seqs
    assert pair_event["seq"] in writer_seqs
    assert peer_dm["seq"] not in writer_seqs


def test_explicit_recipient_ids_contract_validation_and_idempotency(board_team):
    repo, _, group = board_team
    messages = GroupMessages(repo)

    with pytest.raises(ValidationError):
        PublishMessage(text="empty", request_id="v1", recipient_ids=[])
    with pytest.raises(ValidationError):
        PublishMessage(text="dup", request_id="v2", recipient_ids=["审查助手", "审查助手"])
    with pytest.raises(ValidationError):
        PublishMessage(text="both", request_id="v3", recipient_id="审查助手", recipient_ids=["编写助手"])
    with pytest.raises(ValidationError):
        PublishMessage(text="broadcast", request_id="v4", recipient_ids=["审查助手"], broadcast_reason="all")
    with pytest.raises(ValidationError):
        PublishMessage(text="update", request_id="v5", intent="update", recipient_ids=["审查助手"])

    with pytest.raises(GroupPermissionError):
        messages.publish(group.id, PublishMessage(text="bad", request_id="v6", recipient_ids=["stranger"]), None)
    with pytest.raises(GroupConflict):
        messages.publish(group.id, PublishMessage(text="self", request_id="v7", recipient_ids=["审查助手"]), "审查助手")

    cmd = PublishMessage(text="一起看", request_id="multi-1", recipient_ids=["审查助手", "编写助手"])
    first = messages.publish(group.id, cmd, None)
    assert messages.publish(group.id, cmd, None) == first
    assert delivered_targets(repo, first) == {"审查助手", "编写助手"}
    with pytest.raises(GroupConflict):
        messages.publish(
            group.id,
            PublishMessage(text="一起看", request_id="multi-1", recipient_ids=["审查助手", "UI"]),
            None,
        )


def test_group_chat_at_mentions_target_specific_participants(tmp_path):
    repo = GroupRepository(tmp_path)
    chat = GroupMembership(repo).create(CreateGroupChat(
        name="Chat",
        members=[GroupMember(node_id="alpha"), GroupMember(node_id="beta"), GroupMember(node_id="gamma")],
    ))
    messages = GroupMessages(repo)

    single = messages.publish(chat.id, PublishMessage(text="@beta check logs", request_id="c1"), None)
    assert delivered_targets(repo, single) == {"beta"}

    multi = messages.publish(chat.id, PublishMessage(text="@alpha @gamma compare", request_id="c2"), None)
    assert delivered_targets(repo, multi) == {"alpha", "gamma"}

    default_all = messages.publish(chat.id, PublishMessage(text="please ask beta to check", request_id="c3"), None)
    assert delivered_targets(repo, default_all) == {"alpha", "beta", "gamma"}


def test_http_api_resolves_display_name_mentions_and_explicit_recipient_ids():
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        graph = root / "game"
        graph.mkdir()
        nodes = {"Agent_1": "审查助手", "Agent_2": "编写助手", "Agent_3": "测试助手"}
        for node_id, display_name in nodes.items():
            node_dir = graph / node_id
            node_dir.mkdir()
            (node_dir / "config.json").write_text(
                json.dumps({"node_id": node_id, "type_id": "agent_node", "DisplayName": display_name}, ensure_ascii=False),
                encoding="utf-8",
            )

        def require_node(node, _graph, _request):
            if node not in nodes:
                raise HTTPException(404, "node not found")

        core = SimpleNamespace(
            access_api=SimpleNamespace(message_access_metadata=lambda request: {
                "_access_role": "developer" if has_owner_access(request) else "nondeveloper"}),
            graph_runtime=SimpleNamespace(_sanitize_graph_id=lambda value: value.replace("..", ""),
                                          _graph_dir=lambda value: str(root / value)),
            graph_api=SimpleNamespace(require_graph_visible=lambda *args: None),
            node_ops=SimpleNamespace(require_node_visible=require_node,
                                     _node_is_private=lambda _graph, _node: False),
        )
        app = FastAPI()
        register_group_routes(app, core)
        with TestClient(app, client=("127.0.0.1", 50001)) as client:
            created = client.post("/api/graphs/game/groups", json={
                "name": "Team",
                "bounds": {"x": 0, "y": 0, "width": 600, "height": 400},
                "members": [{"node_id": node_id} for node_id in nodes],
            })
            assert created.status_code == 200, created.text
            group_id = created.json()["id"]
            repo = GroupRepository(graph)

            res1 = client.post(f"/api/graphs/game/groups/{group_id}/messages", json={
                "text": "@编写助手 帮我修复一下",
                "request_id": "http-1",
            })
            assert res1.status_code == 200, res1.text
            assert delivered_targets(repo, res1.json()) == {"Agent_2"}

            res2 = client.post(f"/api/graphs/game/groups/{group_id}/messages", json={
                "text": "@审查助手 @测试助手 联合验收",
                "request_id": "http-2",
                "recipient_ids": ["Agent_1", "Agent_3"],
            })
            assert res2.status_code == 200, res2.text
            assert delivered_targets(repo, res2.json()) == {"Agent_1", "Agent_3"}
            assert res2.json()["payload"]["recipient_ids"] == ["Agent_1", "Agent_3"]


def test_node_rename_updates_recipient_ids_in_events_and_requests(board_team):
    repo, _, group = board_team
    messages = GroupMessages(repo)
    cmd = PublishMessage(text="check", request_id="ren-1", recipient_ids=["审查助手", "UI"])
    event = messages.publish(group.id, cmd, None)
    with node_rename(str(repo.path.parent), "UI", "UI_New"):
        pass
    events = repo.events(group.id)["events"]
    updated = next(e for e in events if e["seq"] == event["seq"])
    assert updated["payload"]["recipient_ids"] == ["审查助手", "UI_New"]
    # Retrying with the renamed target matches the rewritten idempotency record.
    retried = messages.publish(
        group.id,
        PublishMessage(text="check", request_id="ren-1", recipient_ids=["审查助手", "UI_New"]),
        None,
    )
    assert retried["seq"] == event["seq"]
