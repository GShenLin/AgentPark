"""Prompt fragment for a skill explicitly selected by the user for this turn."""
from __future__ import annotations

from html import escape
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from nodes.agent_skill_loader import SkillDefinition


_START = "<agentpark_selected_skill>"
_END = "</agentpark_selected_skill>"


def render_selected_skill(skill: SkillDefinition) -> str:
    return "\n".join((
        _START,
        "The user explicitly selected this skill for the current turn. "
        "Apply its instructions to the accompanying user request.",
        f"<name>{escape(skill.name, quote=False)}</name>",
        f"<path>{escape(skill.path, quote=False)}</path>",
        f"<instructions>\n{escape(skill.content, quote=False)}\n</instructions>",
        _END,
    ))


def is_selected_skill_context_text(value: object) -> bool:
    if not isinstance(value, str):
        return False
    text = value.strip()
    return text.startswith(_START) and text.endswith(_END)
