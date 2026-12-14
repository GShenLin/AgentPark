from __future__ import annotations

from typing import Any

from . import workspace_settings


DEFAULT_GRID_CELL_WIDTH = 300
DEFAULT_GRID_CELL_HEIGHT = 320
DEFAULT_NODE_WIDTH = 230
DEFAULT_NODE_HEIGHT = 250

# Dimensions must round-trip losslessly through the browser's JSON numbers.
_MAX_SAFE_INTEGER = (1 << 53) - 1


def normalize_board_layout_settings(value: object) -> dict[str, int]:
    if value is None:
        value = {}
    if not isinstance(value, dict):
        raise ValueError("config.json field 'boardLayout' must be an object")
    return {
        "gridCellWidth": positive_board_dimension(
            value.get("gridCellWidth", DEFAULT_GRID_CELL_WIDTH),
            "config.json field 'boardLayout.gridCellWidth'",
        ),
        "gridCellHeight": positive_board_dimension(
            value.get("gridCellHeight", DEFAULT_GRID_CELL_HEIGHT),
            "config.json field 'boardLayout.gridCellHeight'",
        ),
        "nodeWidth": positive_board_dimension(
            value.get("nodeWidth", DEFAULT_NODE_WIDTH),
            "config.json field 'boardLayout.nodeWidth'",
        ),
        "nodeHeight": positive_board_dimension(
            value.get("nodeHeight", DEFAULT_NODE_HEIGHT),
            "config.json field 'boardLayout.nodeHeight'",
        ),
    }


def read_board_layout_settings(payload: dict[str, Any] | None = None) -> dict[str, int]:
    settings = workspace_settings.load_workspace_settings() if payload is None else payload
    if not isinstance(settings, dict):
        raise ValueError("config/config.json must contain a top-level object")
    return normalize_board_layout_settings(settings.get("boardLayout"))


def board_layout_graph_payload(settings: dict[str, int]) -> dict[str, dict[str, int]]:
    return {
        "grid": {
            "cell_width": int(settings["gridCellWidth"]),
            "cell_height": int(settings["gridCellHeight"]),
        }
    }


def positive_board_dimension(value: object, field: str) -> int:
    message = f"{field} must be a positive safe integer"
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(message)
    if not 1 <= value <= _MAX_SAFE_INTEGER or (isinstance(value, float) and not value.is_integer()):
        raise ValueError(message)
    return int(value)


__all__ = [
    "DEFAULT_GRID_CELL_HEIGHT",
    "DEFAULT_GRID_CELL_WIDTH",
    "DEFAULT_NODE_HEIGHT",
    "DEFAULT_NODE_WIDTH",
    "board_layout_graph_payload",
    "normalize_board_layout_settings",
    "positive_board_dimension",
    "read_board_layout_settings",
]
