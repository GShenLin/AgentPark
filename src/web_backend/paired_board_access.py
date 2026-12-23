"""Board capabilities for an authenticated paired device, independent of portal administration."""

import re

from src.peer_network.contracts import PeerGrant
from .workspace_account_api import is_standard_workspace_request


# Node routes run the backend's require_node_visible dependency, including graph scope.
_SESSION = re.compile(
    r"/api/nodes/instances/[^/]+/sessions(?:/clear-archived|/(?:default|[0-9a-f]{32})"
    r"(?:/(?:copy|move|history|history/delete|messages|draft|live|read|stop|acp-state|acp-controls))?)?"
)
_NODE = re.compile(
    r"/api/nodes/instances/[^/]+/(?:config|state|cli-sessions(?:/select)?|skill-choices|file-choices|files|"
    r"message-queue/[^/]+)"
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
    if (method, path) in {("PUT", "/api/workspace/desktop-conversation"), ("POST", "/api/files/upload")}:
        return True
    if _SESSION.fullmatch(path) or _NODE.fullmatch(path):
        return True
    # Project creation, moves and saves can affect multiple graphs.
    return not grant.graph_ids and bool(_PROJECT.fullmatch(path))
