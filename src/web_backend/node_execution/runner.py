"""Orchestrator service for running individual node iterations."""
from __future__ import annotations

import sys

from nodes.agent_history_background import schedule_agent_history_compaction
from src.cron.schedule import CronWorkspace
from src.node_storage.node_memory_store import NodeMemoryPersistenceError

from ..cron_execution import acknowledge_cron_run
from ..service_host import HostBoundService
from ..shared import _run_node_logic_with_routes
from .context_builder import NodeStopRequested, prepare_iteration_state
from .post_execution import finalize_node_turn
from .turn_executor import execute_node_turn

_FACADE_MODULE = "src.web_backend.graph_node_execution"


class GraphNodeExecution(HostBoundService):
    @staticmethod
    def _facade_callable(name: str, default):
        facade = sys.modules.get(_FACADE_MODULE)
        return getattr(facade, name, default) if facade is not None else default

    def _run_node_logic_with_routes(self, *args, **kwargs):
        fn = self._facade_callable("_run_node_logic_with_routes", _run_node_logic_with_routes)
        return fn(*args, **kwargs)

    def _schedule_compaction(self, **kwargs) -> None:
        fn = self._facade_callable("schedule_agent_history_compaction", schedule_agent_history_compaction)
        fn(**kwargs)

    @acknowledge_cron_run
    def _run_single_node_iteration(
        self,
        *,
        safe_graph_id: str,
        entry: str,
        cfg: dict,
        config_path: str,
        pending_item: dict,
        outgoing: dict[str, list[dict]],
        nodes_dir: str,
        wake_event,
        session_claimed: bool = False,
        cron_workspace: CronWorkspace | None = None,
    ) -> None:
        state = prepare_iteration_state(
            self,
            safe_graph_id=safe_graph_id,
            entry=entry,
            cfg=cfg,
            config_path=config_path,
            pending_item=pending_item,
            session_claimed=session_claimed,
            cron_workspace=cron_workspace,
        )
        if state is None:
            return
        outcome = execute_node_turn(self, state, nodes_dir)
        if outcome is None:
            return
        finalize_node_turn(self, state, outcome, outgoing, wake_event)

    def _emit_runtime_event(
        self,
        *,
        event: str,
        graph_id: str,
        node_id: str,
        node_type_id: str,
        trace_id: str,
        payload: dict,
        delivery_chain: tuple[str, ...] = (),
    ) -> None:
        runtime_events = getattr(self.core, "runtime_events", None)
        emit = getattr(runtime_events, "emit", None)
        if not callable(emit):
            return
        try:
            emit(
                event=event,
                graph_id=graph_id,
                node_id=node_id,
                node_type_id=node_type_id,
                trace_id=trace_id,
                payload=payload,
                **({"delivery_chain": delivery_chain} if delivery_chain else {}),
            )
        except Exception as exc:
            self._log_graph_event(
                graph_id,
                "runtime_event_emit_failed",
                trace_id=trace_id,
                node_instance_id=node_id,
                node_type_id=node_type_id,
                runtime_event=event,
                error=str(exc),
            )

    def _runtime_events_available(self) -> bool:
        runtime_events = getattr(self.core, "runtime_events", None)
        return callable(getattr(runtime_events, "emit", None))

    def _schedule_temporary_receiver_cleanup(self, *, graph_id: str, node_id: str, cfg: dict) -> None:
        runtime_events = getattr(self.core, "runtime_events", None)
        cleanup = getattr(runtime_events, "cleanup", None)
        schedule = getattr(cleanup, "schedule_if_temporary", None)
        if not callable(schedule):
            return
        try:
            schedule(graph_id=graph_id, node_id=node_id, config=cfg)
        except Exception as exc:
            self._log_graph_event(
                graph_id,
                "runtime_event_temporary_cleanup_schedule_failed",
                node_instance_id=node_id,
                error=str(exc),
            )

    def _log_memory_persistence_error(
        self,
        graph_id: str,
        node_id: str,
        node_type_id: str,
        trace_id: str,
        depth: int,
        error: NodeMemoryPersistenceError,
    ) -> None:
        self._log_graph_event(
            graph_id,
            "node_memory_persist_failed",
            trace_id=trace_id,
            node_instance_id=node_id,
            node_type_id=node_type_id,
            depth=depth,
            error=str(error),
            failures=[
                {
                    "target": failure.target,
                    "path": failure.path,
                    "error": failure.error,
                }
                for failure in error.failures
            ],
        )


__all__ = ["GraphNodeExecution", "NodeStopRequested"]
