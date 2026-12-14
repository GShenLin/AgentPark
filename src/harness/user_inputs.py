"""Typed host input polling shared by native protocol owners."""
from collections.abc import Callable

UserInputConsumer = Callable[[], list[str]]


def take_user_inputs(consume: UserInputConsumer | None) -> list[str]:
    if consume is None:
        return []
    messages = consume()
    if not isinstance(messages, list) or any(not isinstance(text, str) or not text.strip() for text in messages):
        raise TypeError("Harness live input consumer must return a list of non-empty strings.")
    return messages
