"""Shared schema builder and answer formatter for structured multi-choice user questions."""
from __future__ import annotations

from typing import Any

from src.user_interaction_schema import InteractionValidationError, normalize_interaction_schema

OTHER_OPTION_VALUE = "__other__"
MAX_QUESTION_FIELDS = 19
_RECOMMENDED_PREFIXES = ("(recommended)", "（推荐）", "(推荐)")


def _is_recommended_option(option_text: object) -> bool:
    cleaned = str(option_text or "").lstrip().lower()
    return any(cleaned.startswith(prefix) for prefix in _RECOMMENDED_PREFIXES)


def _truncate(text: str, limit: int) -> str:
    cleaned = str(text or "").strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(0, limit - 1)].rstrip() + "…"


def _extract_option_text(option: object) -> str:
    if isinstance(option, str):
        return option.strip()
    if isinstance(option, dict):
        for key in ("label", "text", "value", "name"):
            raw = option.get(key)
            if isinstance(raw, str) and raw.strip():
                return raw.strip()
    return ""


def normalize_question_items(raw_questions: object, *, strict: bool = False) -> list[dict[str, Any]]:
    if not isinstance(raw_questions, list):
        if strict:
            raise InteractionValidationError("questions must be a non-empty array")
        return []
    if strict and not raw_questions:
        raise InteractionValidationError("questions must be a non-empty array")
    if strict and len(raw_questions) > MAX_QUESTION_FIELDS:
        raise InteractionValidationError(f"questions supports at most {MAX_QUESTION_FIELDS} items")

    questions: list[dict[str, Any]] = []
    for item in raw_questions:
        if not isinstance(item, dict):
            if strict:
                raise InteractionValidationError("each question must be an object")
            continue
        question_text = str(item.get("question") or "").strip()
        if not question_text:
            if strict:
                raise InteractionValidationError("question text must be a non-empty string")
            continue
        raw_multi = item.get("is_multi_select", False)
        if strict and not isinstance(raw_multi, bool):
            raise InteractionValidationError("is_multi_select must be a boolean")
        raw_options = item.get("options")
        if strict and raw_options is not None and not isinstance(raw_options, list):
            raise InteractionValidationError("options must be an array of strings")
        options: list[str] = []
        if isinstance(raw_options, list):
            for raw_option in raw_options:
                option_text = _extract_option_text(raw_option)
                if option_text:
                    options.append(option_text)
                elif strict:
                    raise InteractionValidationError("each option must be a non-empty string")
        questions.append({
            "question": question_text,
            "options": options,
            "is_multi_select": bool(raw_multi),
        })
    if strict and not questions:
        raise InteractionValidationError("questions must contain at least one valid question")
    return questions


def build_question_interaction_schema(
    questions: list[dict[str, Any]],
    *,
    title: str = "Agent 需要你的确认",
    description: str = "",
    confirm_label: str = "提交回答",
    cancel_label: str = "稍后在对话中回复",
    kind: str = "",
) -> dict[str, Any]:
    if not questions:
        raise ValueError("Question dialog requires at least one question.")
    visible_questions = questions[:MAX_QUESTION_FIELDS]
    fields: list[dict[str, Any]] = []
    multi_question = len(visible_questions) > 1
    for idx, item in enumerate(visible_questions, 1):
        field_id = f"q_{idx}"
        prefix = f"{idx}. " if multi_question else ""
        label = _truncate(f"{prefix}{item['question']}", 500)
        raw_options = item.get("options") if isinstance(item.get("options"), list) else []
        if raw_options:
            max_opts = 100 if item.get("is_multi_select") else 99
            options = [
                {
                    "value": str(opt_idx),
                    "label": _truncate(f"[{opt_idx}] {opt_text}", 500),
                    "disabled": False,
                }
                for opt_idx, opt_text in enumerate(raw_options[:max_opts], 1)
            ]
            if item.get("is_multi_select"):
                fields.append({
                    "id": field_id,
                    "type": "multiselect",
                    "label": label,
                    "description": "可多选；如需自定义回答请在下方补充说明填写。",
                    "required": False,
                    "options": options,
                })
            else:
                recommended_value = next(
                    (
                        str(opt_idx)
                        for opt_idx, opt_text in enumerate(raw_options[:max_opts], 1)
                        if _is_recommended_option(opt_text)
                    ),
                    "",
                )
                options.append({
                    "value": OTHER_OPTION_VALUE,
                    "label": "其他（在下方补充说明中填写）",
                    "disabled": False,
                })
                field: dict[str, Any] = {
                    "id": field_id,
                    "type": "select",
                    "label": label,
                    "required": True,
                    "options": options,
                }
                if recommended_value:
                    field["default"] = recommended_value
                fields.append(field)
        else:
            fields.append({
                "id": field_id,
                "type": "textarea",
                "label": label,
                "placeholder": "请输入你的回答",
                "required": True,
            })

    fields.append({
        "id": "custom_note",
        "type": "textarea",
        "label": "补充说明 / 自定义回答",
        "placeholder": "如选择了“其他”或有额外要求，可在此补充",
        "required": False,
    })

    schema = normalize_interaction_schema(
        title=_truncate(title or "Agent 需要你的确认", 500),
        description=_truncate(description, 4000),
        fields=fields,
        confirm_label=_truncate(confirm_label or "提交回答", 80),
    )
    if kind:
        schema["kind"] = kind
    if cancel_label:
        schema["cancel_label"] = _truncate(cancel_label, 80)
    return schema


def format_question_answers(
    questions: list[dict[str, Any]],
    response: dict[str, Any],
) -> tuple[str, list[dict[str, Any]]]:
    if not isinstance(response, dict):
        return "", []
    values = response.get("values")
    if not isinstance(values, dict):
        return "", []

    visible_questions = questions[:MAX_QUESTION_FIELDS]
    custom_note = str(values.get("custom_note") or "").strip()
    blocks: list[str] = []
    structured: list[dict[str, Any]] = []
    answered_any = False

    for idx, item in enumerate(visible_questions, 1):
        field_id = f"q_{idx}"
        raw_value = values.get(field_id)
        options = item.get("options") if isinstance(item.get("options"), list) else []
        answer_text = ""
        selected_items: list[str] = []
        used_other = False

        if options:
            if item.get("is_multi_select"):
                chosen_ids = raw_value if isinstance(raw_value, list) else []
                chosen_labels: list[str] = []
                for choice in chosen_ids:
                    if isinstance(choice, str) and choice.isdigit():
                        opt_idx = int(choice)
                        if 1 <= opt_idx <= len(options):
                            opt_text = options[opt_idx - 1]
                            selected_items.append(opt_text)
                            chosen_labels.append(f"[{opt_idx}] {opt_text}")
                if chosen_labels:
                    answer_text = ", ".join(chosen_labels)
                    answered_any = True
            else:
                if raw_value == OTHER_OPTION_VALUE:
                    used_other = True
                    answer_text = "其他（见下方补充说明）"
                    if custom_note:
                        answered_any = True
                elif isinstance(raw_value, str) and raw_value.isdigit():
                    opt_idx = int(raw_value)
                    if 1 <= opt_idx <= len(options):
                        opt_text = options[opt_idx - 1]
                        selected_items.append(opt_text)
                        answer_text = f"[{opt_idx}] {opt_text}"
                        answered_any = True
        else:
            text_answer = str(raw_value or "").strip()
            if text_answer:
                selected_items.append(text_answer)
                answer_text = text_answer
                answered_any = True

        structured.append({
            "question": item["question"],
            "selected": selected_items,
            "used_other": used_other,
        })
        if answer_text:
            blocks.append(f"{idx}. {item['question']}\n回答: {answer_text}")

    if custom_note:
        answered_any = True
        blocks.append(f"补充说明: {custom_note}")

    if not answered_any:
        return "", structured
    return "\n\n".join(blocks), structured


def build_default_question_response(
    questions: list[dict[str, Any]],
    schema: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Resolve default option values for structured questions; return None if any question lacks a default."""
    visible_questions = questions[:MAX_QUESTION_FIELDS]
    if not visible_questions:
        return None
    fields_by_id: dict[str, dict[str, Any]] = {}
    if isinstance(schema, dict) and isinstance(schema.get("fields"), list):
        for field in schema["fields"]:
            if isinstance(field, dict) and isinstance(field.get("id"), str):
                fields_by_id[field["id"]] = field

    values: dict[str, Any] = {}
    for idx, item in enumerate(visible_questions, 1):
        field_id = f"q_{idx}"
        field = fields_by_id.get(field_id, {})
        raw_options = item.get("options") if isinstance(item.get("options"), list) else []
        if raw_options:
            max_opts = 100 if item.get("is_multi_select") else 99
            usable_options = raw_options[:max_opts]
            valid_indices = {str(opt_idx) for opt_idx in range(1, len(usable_options) + 1)}
            if item.get("is_multi_select"):
                schema_default = field.get("default")
                if (
                    isinstance(schema_default, list)
                    and schema_default
                    and all(isinstance(v, str) and v in valid_indices for v in schema_default)
                ):
                    values[field_id] = list(dict.fromkeys(schema_default))
                else:
                    recommended = [
                        str(opt_idx)
                        for opt_idx, opt_text in enumerate(usable_options, 1)
                        if _is_recommended_option(opt_text)
                    ]
                    values[field_id] = recommended or ["1"]
            else:
                schema_default = field.get("default")
                if (
                    isinstance(schema_default, str)
                    and schema_default != OTHER_OPTION_VALUE
                    and schema_default in valid_indices
                ):
                    values[field_id] = schema_default
                else:
                    recommended = next(
                        (
                            str(opt_idx)
                            for opt_idx, opt_text in enumerate(usable_options, 1)
                            if _is_recommended_option(opt_text)
                        ),
                        "",
                    )
                    values[field_id] = recommended or "1"
        else:
            schema_default = field.get("default")
            if isinstance(schema_default, str) and schema_default.strip():
                values[field_id] = schema_default.strip()
            else:
                return None

    values["custom_note"] = ""
    return {"values": values, "files": {}}
