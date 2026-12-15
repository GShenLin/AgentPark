from nodes.base_node import BaseNode
from src.harness.acp_targets import DEFAULT_CONFIG
from src.harness.config import CONNECT_AGENTPARK_MCP_SCHEMA
from src.harness.node import HarnessNode


class Node(HarnessNode):
    harness_id = 'acp_agent'
    name = 'ACP Agent'
    description = 'Run AgentPark Agent or another ACP agent with its own tools and session settings.'
    live_user_input = True
    common_config_defaults = {
        **HarnessNode.common_config_defaults,
        'remote_enabled': BaseNode.common_config_defaults['remote_enabled'],
        'remote_worker_id': BaseNode.common_config_defaults['remote_worker_id'],
    }
    common_config_schema = {
        **HarnessNode.common_config_schema,
        'remote_enabled': BaseNode.common_config_schema['remote_enabled'],
        'remote_worker_id': BaseNode.common_config_schema['remote_worker_id'],
    }
    config_defaults = {
        'acp_config': DEFAULT_CONFIG,
        'approval_mode': 'interactive',
        'connect_agentpark_mcp': False,
        'instruction': '',
    }
    config_schema = {
        'acp_config': {'type': 'json', 'label': 'ACP Agent', 'default': DEFAULT_CONFIG},
        'approval_mode': {'type': 'select', 'label': '工具审批', 'default': 'interactive',
                          'options': [{'value': 'interactive', 'label': '交互审批（允许本次 / 拒绝）'},
                                      {'value': 'yolo', 'label': 'YOLO（自动允许所有工具请求）'}],
                          'description': 'YOLO 自动同意目标的单次授权请求；目标提供原生免审批启动参数时也会启用。可执行命令和修改文件，仅在可信工作区启用。'},
        'connect_agentpark_mcp': CONNECT_AGENTPARK_MCP_SCHEMA,
        'instruction': {'type': 'text', 'label': 'instruction'},
    }
    # Native target sessions have no AgentPark model-provider binding.
    get_config_schema = BaseNode.get_config_schema
