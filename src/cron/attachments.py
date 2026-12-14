"""Resolve durable attachment references against the server's upload store."""
from pathlib import Path

from .schedule import JobAttachment


def resolve_uploaded_attachment(attachment: JobAttachment, uploads: Path) -> JobAttachment:
    path = Path(attachment.path)
    if not path.is_absolute():
        raise ValueError("scheduled attachments must be uploaded first")
    resolved = path.resolve()
    if not resolved.is_relative_to(uploads.resolve()) or not resolved.is_file():
        raise ValueError(f"scheduled attachment is missing or outside the upload store: {attachment.name}")
    return attachment.model_copy(update={"path": str(resolved)})
