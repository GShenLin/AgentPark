"""Explicit skill selections are message metadata, never parsed from prompt text."""

class SkillSelectionError(ValueError):
    pass


def requested_skills(message: dict) -> tuple[str, ...]:
    selection = None
    for part in message["parts"]:
        meta = part.get("meta") if part["type"] == "meta" else None
        if not isinstance(meta, dict) or "requested_skills" not in meta:
            continue
        if selection is not None:
            raise SkillSelectionError("Provide only one skill selection per message.")
        names = meta["requested_skills"]
        if (not isinstance(names, list) or not names or
                any(not isinstance(name, str) or not name or name != name.strip() for name in names)):
            raise SkillSelectionError("requested_skills must contain exact, non-empty skill references.")
        selection = tuple(dict.fromkeys(names))
    if selection and message["role"] != "user":
        raise SkillSelectionError("Only user messages can select skills.")
    return selection or ()
