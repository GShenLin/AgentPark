import pytest

from src.cli_provider_runtime.responses_conversion import responses_request_to_canonical
from src.cli_provider_runtime.contracts import CodexProtocolError


def message(**extra):
    return {"type": "agent_message", "author": "/root/child", "recipient": "/root",
        "content": [{"type": "input_text", "text": "Result:\n"},
                    {"type": "encrypted_content", "encrypted_content": "exact native content"}], **extra}


def test_native_inter_agent_content_and_routing_are_preserved_in_order():
    request = responses_request_to_canonical({"input": [{"role": "user", "content": "start"}, message()]}, model="test")
    assert [m.role for m in request.messages] == ["user", "user"]
    text = request.messages[-1].content
    assert '"author": "/root/child"' in text and '"recipient": "/root"' in text
    assert text.endswith("Result:\nexact native content")


@pytest.mark.parametrize("item", [message(author=""), message(recipient=None), message(content=[]),
    message(content=[{"type": "unknown", "text": "do not drop"}]),
    message(content=[{"type": "encrypted_content", "encrypted_content": {"unstructured": True}}])])
def test_invalid_agent_messages_are_explicit_errors(item):
    with pytest.raises(CodexProtocolError):
        responses_request_to_canonical({"input": [item]}, model="test")
