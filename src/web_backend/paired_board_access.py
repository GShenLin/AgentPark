"""Board capabilities for an authenticated paired device, independent of portal administration."""

import re

from src.peer_network.contracts import PeerGrant
from .workspace_account_api import is_standard_workspace_request


# Node routes run the backend's require_node_visible dependency, including graph scope.
_SESSION = re.compile(
    r"/api/nodes/instances/[^/]+/sessions(?:/clear-archived|/read-group-tasks|/(?:default|[0-9a-f]{32})"
    r"(?:/(?:copy|move|history|history/delete|messages|draft|live|read|stop|acp-state|acp-controls|knowledge-deposit))?)?"
)
_NODE = re.compile(
    r"/api/nodes/instances/[^/]+/(?:config|state|path|cli-sessions(?:/select)?|skill-choices|file-choices|files|"
    r"git/(?:status|diff|file|action)|schedules(?:/[^/]+)?|harness-process|open-diagnostics|"
    r"memory/messages/[^/]+|pending/pop|message-queue/[^/]+)"
)
# Graph-scoped routes run require_graph_visible (and require_node_visible where applicable).
_GRAPH_SCOPED = re.compile(
    r"/api/graphs/[^/]+/(?:harness-processes|group-chats|group-members/[^/]+|"
    r"groups(?:/assign|/[^/]+(?:/(?:plan|leader|events|messages|deliveries|tasks(?:/[^/]+)?|members/[^/]+))?)?|"
    r"nodes/[^/]+/knowledge-deposit(?:/turns/[^/]+)?)"
)
_PROJECT = re.compile(
    r"/api/(?:graphs(?:/[^/]+(?:/name|/emit)?)?|"
    r"nodes/(?:templates/[^/]+|instances(?:/[^/]+(?:/clone|/rename|/move|/clear-memory)?)?)|"
    r"profiles/(?:agents|graphs|agent-folders)|skills|undo/[^/]+)"
)


def allows_paired_request(grant: PeerGrant, method: str, path: str) -> bool:
    if grant.read_only and method != "GET":
        return False
    if is_standard_workspace_request(method, path):
        return True
    if grant.read_only:
        return False
    if (method, path) in {
        ("PUT", "/api/workspace/desktop-conversation"),
        ("POST", "/api/files/upload"),
        ("GET", "/api/acp/targets"),
        ("POST", "/api/acp/controls"),
    }:
        return True
    if _SESSION.fullmatch(path) or _NODE.fullmatch(path) or _GRAPH_SCOPED.fullmatch(path):
        return True
    # Project creation, moves and saves can affect multiple graphs.
    return not grant.graph_ids and bool(_PROJECT.fullmatch(path))
