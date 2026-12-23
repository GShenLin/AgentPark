from .domain_base import DomainBase
from .node_async_runs import NodeAsyncRuns
from .node_catalog import NodeCatalog
from .node_cron_api import NodeCronApi
from .cli_session_runtime import CliSessionRuntime
from .node_instance_deletion import NodeInstanceDeletion
from .node_instance_files import NodeInstanceFiles
from .node_instance_config_query import NodeInstanceConfigQuery
from .node_instance_queue import NodeInstanceQueue
from .node_message_queue import NodeMessageQueue
from .node_sessions_api import NodeSessionsApi
from .node_session_tree_api import NodeSessionTreeApi
from .node_skill_selection import NodeSkillSelection
from .node_file_mentions import NodeFileMentions
from .node_git_api import NodeGitApi
from .node_instance_registry import NodeInstanceRegistry
from .node_instance_move import NodeInstanceMove
from .node_instance_runtime import NodeInstanceRuntime
from .node_visibility import NodeVisibilityService
from .shared import *


class NodeOpsDomain(DomainBase):
    def _iter_service_targets(self) -> tuple[object, ...]:
        try:
            cached = object.__getattribute__(self, "_service_targets_cache")
        except AttributeError:
            cached = None
        if cached is None:
            cached = (
                NodeCatalog(self),
                NodeCronApi(self),
                CliSessionRuntime(self),
                NodeInstanceDeletion(self),
                NodeInstanceFiles(self),
                NodeInstanceConfigQuery(self),
                NodeInstanceRegistry(self),
                NodeInstanceMove(self),
                NodeInstanceRuntime(self),
                NodeInstanceQueue(self),
                NodeMessageQueue(self),
                NodeSessionsApi(self),
                NodeSessionTreeApi(self),
                NodeSkillSelection(self),
                NodeFileMentions(self),
                NodeGitApi(self),
                NodeAsyncRuns(self),
                NodeVisibilityService(self),
            )
            object.__setattr__(self, "_service_targets_cache", cached)
        return cached


__all__ = ["NodeOpsDomain"]
