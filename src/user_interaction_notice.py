"""Notify desktop and browser clients of durable interaction transitions."""
import json

from src.tool.tool_event_protocol import RuntimeNoticeEvent


def interaction_notice(request: dict, stage: str) -> dict:
    schema, owner = request['schema'], request['agent']
    permission = schema.get('kind') == 'acp_permission'
    message = {'request_id': request['id'], 'status': request['status'], 'title': schema['title'],
               'description': '' if permission else schema['description'], **owner}
    return RuntimeNoticeEvent(message=json.dumps(message, ensure_ascii=False, sort_keys=True),
                              source='user_interaction', stage=stage,
                              name='acp_permission' if permission else 'ask_user').to_payload()
