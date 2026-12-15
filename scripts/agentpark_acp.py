"""Standalone stdio entry point. May be started from an editor's project directory."""
from pathlib import Path
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from src.acp_agent.launch import main

    raise SystemExit(main())
