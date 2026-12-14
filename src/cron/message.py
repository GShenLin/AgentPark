from src.message_protocol import build_resource_part, build_text_envelope


def run_message(run: dict) -> dict:
    message = build_text_envelope(run["prompt"], role="user")
    message["id"] = message["trace_id"] = run["id"]
    message["parts"].extend(
        build_resource_part(uri=file["path"], name=file["name"], kind=file["kind"], mime=file["mime"], source="cron")
        for file in run["attachments"]
    )
    return message
