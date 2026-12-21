from nodes.base_node import BaseNode
from src.capabilities.registry import CapabilityRegistry
from src.harness.acp_targets import DEFAULT_CONFIG
from src.harness.node import HarnessNode
from src.mcp.harness_bridge import AGENTPARK_MCP_SERVER_NAME


_BUILTIN_COMPANION_MCP_OPTION = {
    'value': AGENTPARK_MCP_SERVER_NAME,
    'label': 'AgentPark Companion MCP (built-in)',
    'kind': 'mcp',
    'description': '向当前节点注入 AgentPark 本地 Companion MCP，使外部 CLI 可调用知识库、节点编排、协作组与工作区状态工具。',
    'source': 'builtin',
    'status': 'available',
    'effective': 'next_agent_run',
}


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
        'mcp_servers': [],
        'instruction': '',
    }
    config_schema = {
        'acp_config': {'type': 'json', 'label': 'ACP Agent', 'default': DEFAULT_CONFIG},
        'approval_mode': {'type': 'select', 'label': '工具审批', 'default': 'interactive',
                          'options': [{'value': 'interactive', 'label': '交互审批（允许本次 / 拒绝）'},
                                      {'value': 'yolo', 'label': 'YOLO（自动允许所有工具请求）'}],
                          'description': 'YOLO 自动同意目标的单次授权请求；目标提供原生免审批启动参数时也会启用。可执行命令和修改文件，仅在可信工作区启用。'},
        'mcp_servers': {
            'type': 'multiselect',
            'label': 'mcp_servers',
            'options': [],
            'description': '自由选择要注入到当前 ACP 会话的 MCP 服务（包含内置 AgentPark Companion MCP、全局 MCP 与已暴露为 MCP 的工具集）。协作组成员会自动启用 AgentPark Companion MCP。',
        },
        'instruction': {'type': 'text', 'label': 'instruction'},
    }

    # Native target sessions have no AgentPark model-provider binding.
    def get_config_schema(self, context: dict | None = None) -> dict:
        schema = BaseNode.get_config_schema(self, context)
        ctx = context if isinstance(context, dict) else {}
        selected = set(ctx.get('mcp_servers') or []) if isinstance(ctx.get('mcp_servers'), list) else set()
        # Exclude built-in 'agentpark' from CapabilityRegistry lookup so it isn't flagged unavailable.
        registry_ctx = {
            **ctx,
            'mcp_servers': [name for name in selected if name != AGENTPARK_MCP_SERVER_NAME],
        }
        discovered = list(
            (CapabilityRegistry().discover_payload(registry_ctx, kinds=('mcp',)).get('mcp') or {}).get('available') or []
        )
        companion_enabled = AGENTPARK_MCP_SERVER_NAME in selected
        companion_option = {
            **_BUILTIN_COMPANION_MCP_OPTION,
            'enabled': companion_enabled,
            'status': 'selected' if companion_enabled else 'available',
        }
        options = [
            companion_option,
            *(item for item in discovered if isinstance(item, dict) and item.get('value') != AGENTPARK_MCP_SERVER_NAME),
        ]
        field_schema = dict(schema.get('mcp_servers') or {})
        field_schema['type'] = 'multiselect'
        field_schema['options'] = options
        schema['mcp_servers'] = field_schema
        return schema
