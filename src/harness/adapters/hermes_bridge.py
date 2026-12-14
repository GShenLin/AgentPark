"""Pin a standalone bridge generation to the lifetime of its importing host.

Resident hosts must never launch newly edited runner files with an older adapter.
Capture all bridge sources at import, then materialize that exact generation for
each node. Native conversation state remains separate from these immutable files.
"""
import hashlib
from pathlib import Path

from src.file_transaction import atomic_write_text


_DIRECTORY = Path(__file__).parent
_SOURCES = {name: (_DIRECTORY / name).read_text(encoding="utf-8") for name in (
    "hermes_runner.py", "hermes_input.py", "hermes_completion.py", "hermes_protocol.py")}
_GENERATION = hashlib.sha256("\n".join(name + "\n" + source for name, source in sorted(_SOURCES.items()))
                             .encode("utf-8")).hexdigest()


def launch_path(state_dir: Path) -> Path:
    bundle = state_dir / "bridge" / _GENERATION
    bundle.mkdir(parents=True, exist_ok=True)
    for name, source in _SOURCES.items():
        path = bundle / name
        if path.exists():
            if path.read_text(encoding="utf-8") != source:
                raise RuntimeError(f"Hermes bridge generation was modified: {path}")
        else:
            atomic_write_text(str(path), source, encoding="utf-8")
    return bundle / "hermes_runner.py"
