"""Lightweight built-in stdio MCP configuration builders for Computer Use.

Kept free of heavy capture/realtime/numpy runtime imports so agent capability
discovery never pulls native imaging or BLAS libraries into unrelated processes.
"""
from __future__ import annotations

from pathlib import Path
import sys
from typing import Any

from src.computer_use_settings import (
    ComputerUseComplexSettings,
    ComputerUseMcpSettings,
    load_computer_use_settings,
)
from src.workspace_settings import get_workspace_root

_PROJECT_ROOT = str(Path(__file__).resolve().parents[2])


def build_computer_use_stdio_mcp_config(
    cfg: ComputerUseMcpSettings | None = None,
    *,
    workspace_root: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """Build the built-in AgentPark MCP server entry for Computer Use."""
    settings = cfg or load_computer_use_settings().mcp
    root = str(workspace_root or get_workspace_root()).strip()
    env: dict[str, str] = {
        'AGENTPARK_WORKSPACE_ROOT': root,
        'PYTHONPATH': _PROJECT_ROOT,
        'PYTHONUTF8': '1',
        'PYTHONIOENCODING': 'utf-8',
    }
    return settings.server_name, {
        'label': 'Computer Use',
        'description': 'Inspect and control Windows windows, desktop UI, and real-time PC games.',
        'transport': 'stdio',
        'command': sys.executable,
        'args': ['-m', 'src.computer_use.mcp'],
        'cwd': root,
        'env': env,
    }


def build_computer_use_complex_stdio_mcp_config(
    cfg: ComputerUseComplexSettings | None = None,
    *,
    workspace_root: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """Build the built-in AgentPark MCP server entry for Computer Use (Complex Mode)."""
    settings = cfg or load_computer_use_settings().complex
    root = str(workspace_root or get_workspace_root()).strip()
    env: dict[str, str] = {
        'AGENTPARK_WORKSPACE_ROOT': root,
        'PYTHONPATH': _PROJECT_ROOT,
        'PYTHONUTF8': '1',
        'PYTHONIOENCODING': 'utf-8',
    }
    return settings.server_name, {
        'label': 'Computer Use (Complex Mode)',
        'description': 'Goal-level autonomous Coach + 60Hz reflex/SubPolicy + FlightRecorder controller for complex PC games and workflows.',
        'transport': 'stdio',
        'command': sys.executable,
        'args': ['-m', 'src.computer_use.complex_mcp'],
        'cwd': root,
        'env': env,
    }


__all__ = [
    'build_computer_use_complex_stdio_mcp_config',
    'build_computer_use_stdio_mcp_config',
]
