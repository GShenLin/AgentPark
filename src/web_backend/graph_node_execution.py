"""Facade module re-exporting GraphNodeExecution and monkeypatchable seams."""
from nodes.agent_history_background import schedule_agent_history_compaction

from .node_execution import GraphNodeExecution, NodeStopRequested
from .shared import _run_node_logic_with_routes

__all__ = [
    "GraphNodeExecution",
    "NodeStopRequested",
    "_run_node_logic_with_routes",
    "schedule_agent_history_compaction",
]
