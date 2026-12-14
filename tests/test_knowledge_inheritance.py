import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from src.agent_groups.contracts import CreateGroup, UpdateGroup
from src.agent_groups.membership import GroupMembership
from src.agent_groups.repository import GroupRepository
from src.knowledge.node_access import effective_knowledge_ids
from src.node_storage.graph_config_file import read_graph_config, write_graph_config
from src.web_backend.graph_runtime_registry import GraphConfigReadError
from tests.test_node_knowledge import libraries  # shared isolated catalog fixture


def make_group(graph, members, ids):
    return GroupMembership(GroupRepository(graph)).create(CreateGroup(
        name="Team", members=[{"node_id": node} for node in members],
        bounds={"x": 0, "y": 0, "width": 600, "height": 400}, knowledge_ids=ids))


def test_union_tracks_membership_graph_and_local_selection_without_copying(tmp_path):
    graph = tmp_path / "graph"
    node = graph / "agent"
    node.mkdir(parents=True)
    config = node / "config.json"
    config.write_text('{"knowledge_ids":["local","shared"]}', encoding="utf-8")
    write_graph_config(str(graph / "config.json"), {"knowledge_ids": ["graph", "shared"]})
    group = make_group(graph, ["agent"], ["group", "shared"])
    membership = GroupMembership(GroupRepository(graph))

    def resolve():
        return effective_knowledge_ids(tmp_path, json.loads(config.read_text())["knowledge_ids"],
                                       node_id="agent", node_directory=node)

    assert resolve() == ("graph", "shared", "group", "local")
    assert effective_knowledge_ids(tmp_path, [], node_id="new", node_directory=graph / "new") == ("graph", "shared")
    membership.move("new", group.id, expected_source=None)
    assert effective_knowledge_ids(tmp_path, [], node_id="new", node_directory=graph / "new") == ("graph", "shared", "group")
    membership.move("agent", None, expected_source=group.id)
    assert resolve() == ("graph", "shared", "local")
    write_graph_config(str(graph / "config.json"), {"knowledge_ids": []})
    assert resolve() == ("local", "shared")
    assert json.loads(config.read_text()) == {"knowledge_ids": ["local", "shared"]}
    # Moving across graphs uses the destination scope, even for an identical node ID.
    other = tmp_path / "other"
    other.mkdir()
    write_graph_config(str(other / "config.json"), {"knowledge_ids": ["destination"]})
    assert effective_knowledge_ids(tmp_path, ["local"], node_id="agent", node_directory=other / "agent") == ("destination", "local")


def test_dissolved_group_and_cleared_selection_stop_inheriting(tmp_path):
    group = make_group(tmp_path, ["agent"], ["group"])
    membership = GroupMembership(GroupRepository(tmp_path))
    resolve = lambda: effective_knowledge_ids(tmp_path, [], node_id="agent", node_directory=tmp_path / "agent")
    assert resolve() == ("group",)
    group = membership.configure(group.id, group.revision, knowledge_ids=[])
    assert resolve() == ()
    group = membership.configure(group.id, group.revision, knowledge_ids=["restored"])
    membership.dissolve(group.id, group.revision)
    assert resolve() == ()


@pytest.mark.parametrize("invalid", [None, "id", [1], [""], [" id "]])
def test_scope_contracts_reject_invalid_ids(tmp_path, invalid):
    with pytest.raises(ValidationError):
        UpdateGroup(expected_revision=1, knowledge_ids=invalid)
    with pytest.raises(ValueError, match="knowledge_ids"):
        write_graph_config(str(tmp_path / "config.json"), {"knowledge_ids": invalid})
    (tmp_path / "config.json").write_text(json.dumps({"knowledge_ids": invalid}), encoding="utf-8")
    with pytest.raises(GraphConfigReadError, match="knowledge_ids"):
        read_graph_config(str(tmp_path / "config.json"))


@pytest.mark.parametrize("scope", ["graph", "group"])
def test_inherited_selection_activates_real_node_tools(monkeypatch, libraries, tmp_path, scope):
    from types import SimpleNamespace
    import nodes.agent_node as module
    from src.tool.base_tool import BaseTool
    from tests.agent_invocation_helpers import configured_fake

    catalog, first, second, _ = libraries
    graph = tmp_path / "graph"
    node_dir = graph / "agent"
    node_dir.mkdir(parents=True)
    if scope == "graph":
        write_graph_config(str(graph / "config.json"), {"knowledge_ids": [first, second]})
    else:
        make_group(graph, ["agent"], [first, second])
    monkeypatch.setattr("nodes.agent_support.capability_setup.get_workspace_root", lambda: str(catalog.workspace))
    monkeypatch.setattr(module, "get_workspace_root", lambda: str(catalog.workspace))
    monkeypatch.setattr(module.ConfigLoader, "get_provider_config", lambda *args: {"supportmode": ["chat"]})
    agent = SimpleNamespace(config={}, messages=[])
    agent.tools = BaseTool(agent)
    agent.addTool = agent.tools.addTool
    agent.Message = lambda role, content, **kwargs: agent.messages.append({"role": role, "content": content})
    agent.Send = lambda **kwargs: "ok"
    monkeypatch.setattr(module, "create_agent", lambda *args, **kwargs: configured_fake(agent, kwargs.get("agent_config")))
    node = module.Node()
    monkeypatch.setattr(node, "_resolve_memory_path", lambda ctx: str(node_dir / "memory.md"))
    monkeypatch.setattr(node, "_resolve_messages_path", lambda ctx: str(node_dir / "messages.jsonl"))
    assert node.on_input("hello", {"node_instance_id": "agent", "provider_id": "test-chat", "knowledge_ids": []})["display"] == "ok"
    assert "skill__knowledge__search" in agent.tools.function_map
    result = json.loads(agent.tools.execute_tool("skill__knowledge__list", {}))
    assert result["status"] == "success", result
    assert [item["id"] for item in json.loads(result["stdout"])["libraries"]] == [first, second]


def test_missing_inherited_library_fails_explicitly(monkeypatch, libraries, tmp_path):
    from nodes.agent_support.capability_setup import resolve_agent_capabilities
    catalog, *_ = libraries
    monkeypatch.setattr("nodes.agent_support.capability_setup.get_workspace_root", lambda: str(catalog.workspace))
    graph = tmp_path / "graph"
    graph.mkdir()
    write_graph_config(str(graph / "config.json"), {"knowledge_ids": ["deleted"]})
    with pytest.raises(ValueError, match="不存在"):
        resolve_agent_capabilities(lambda key, default: default, node_id="agent", node_directory=graph / "agent")
