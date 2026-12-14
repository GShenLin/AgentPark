"""Pure grid geometry and placement searches shared by node creation paths."""
from __future__ import annotations

import heapq
import math
from typing import Literal

from src.board_layout_settings import DEFAULT_NODE_HEIGHT, DEFAULT_NODE_WIDTH

DEFAULT_GRID_COLUMNS = 4


def node_grid_span(
    ui: dict[str, int],
    cell_width: int,
    cell_height: int,
    *,
    default_width: int = DEFAULT_NODE_WIDTH,
    default_height: int = DEFAULT_NODE_HEIGHT,
) -> tuple[int, int]:
    width = int(ui.get("width", default_width))
    height = int(ui.get("height", default_height))
    return max(1, math.ceil(width / cell_width)), max(1, math.ceil(height / cell_height))


def grid_rectangle_cells(grid_x: int, grid_y: int, span_x: int, span_y: int) -> set[tuple[int, int]]:
    return {
        (x, y)
        for y in range(grid_y, grid_y + max(1, span_y))
        for x in range(grid_x, grid_x + max(1, span_x))
    }


def find_available_grid_origin(
    occupied: set[tuple[int, int]],
    *,
    span_x: int = 1,
    span_y: int = 1,
    preferred: tuple[int, int] | None = None,
    distance_scale: tuple[int, int] = (1, 1),
    search: Literal["nearest", "right"] = "nearest",
) -> tuple[int, int]:
    def available(origin: tuple[int, int]) -> bool:
        return not (grid_rectangle_cells(origin[0], origin[1], span_x, span_y) & occupied)

    if search not in {"nearest", "right"}:
        raise ValueError(f"unknown grid search: {search}")
    if search == "right":
        if preferred is None:
            raise ValueError("rightward grid search requires an origin")
        x, y = max(0, int(preferred[0])), max(0, int(preferred[1]))
        while not available((x, y)):
            x += 1
        return x, y

    if preferred is None:
        index = 0
        while True:
            candidate = (index % DEFAULT_GRID_COLUMNS, index // DEFAULT_GRID_COLUMNS)
            if available(candidate):
                return candidate
            index += 1

    preferred_x = max(0, int(preferred[0]))
    preferred_y = max(0, int(preferred[1]))
    scale_x = max(1, int(distance_scale[0]))
    scale_y = max(1, int(distance_scale[1]))
    candidates: list[tuple[int, int, int]] = [(0, preferred_y, preferred_x)]
    queued = {(preferred_x, preferred_y)}
    while candidates:
        _, y, x = heapq.heappop(candidates)
        candidate = (x, y)
        if available(candidate):
            return candidate
        for next_x, next_y in ((x - 1, y), (x + 1, y), (x, y - 1), (x, y + 1)):
            if next_x < 0 or next_y < 0 or (next_x, next_y) in queued:
                continue
            queued.add((next_x, next_y))
            distance_squared = (
                ((next_x - preferred_x) * scale_x) ** 2
                + ((next_y - preferred_y) * scale_y) ** 2
            )
            heapq.heappush(candidates, (distance_squared, next_y, next_x))
    raise RuntimeError("failed to find an available grid origin")
