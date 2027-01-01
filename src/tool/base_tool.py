import json
import re
import threading

from .toolset_registry import resolve_toolset, load_toolset_config
from .tool_prompts import apply_tool_prompt
from .tool_load_errors import ToolLoadError
from .tool_function_execution import execute_local_tool_function
from .tool_invocation import invoke_tool_function
from .tool_tasks import resolve_tool_exclusive_key
from .tool_task_tools import TASK_CONTROL_TOOLS, control_declarations

from .tool_event_protocol import build_tool_call_end, build_tool_call_start, elapsed_ms, emit_tool_event, now_monotonic
from .tool_call_protocol import ensure_json_text, ToolCallEnvelope, ToolCallExecution
from .tool_execution_result import attach_memory_persistence_warning as _attach_memory_persistence_warning, build_error_result, build_user_stopped_result, normalize_tool_execution_result
from .tool_result_processing import process_tool_result, process_tool_result_outcome
from .tool_image_artifacts import materialize_tool_images
from .tool_timeout_config import resolve_tool_timeout_seconds, ToolTimeoutConfigError
from .tool_rw_lock import ConcurrencyMode, acquire_reserved_rw_ticket, resolve_tool_concurrency_mode
from .subagent_tracker import tool_call_id_scope
from src.permissions.pre_tool_use import run_pre_tool_use_for_call
from src.runtime_cancellation import (
    CancellationRequested, cancel_source_from_agent, combine_cancel_sources,
    is_cancel_requested, raise_if_cancel_requested, tool_call_cancellation_scope,
)
from src.remote_workspace import dispatch_remote_workspace_tool


class BaseTool:
    _TOOL_FUNCTION_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]+$")
    _PREFLIGHT_TOOL_NAMES = {"read_file", "rg_search_text", "rg_list_files", "execute_console_command"}

    def __init__(self, agent, *, prompt_overrides=None):
        self.agent = agent
        self.prompt_overrides = dict(load_toolset_config()["tool_prompts"] if prompt_overrides is None else prompt_overrides)
        self.tool_declarations = []
        self.function_map = {}
        self.tool_concurrency_modes: dict[str, ConcurrencyMode] = {}
        self.deferred_declarations = {}
        self._prepare_hooks = []
        from .tool_arg_validation import ToolRetryTracker
        self._retry_tracker = ToolRetryTracker()
        self.preflight_enabled = True
        for declaration in control_declarations():
            name = declaration["function"]["name"]
            self.register_deferred_tool(declaration, TASK_CONTROL_TOOLS[name])

    def addTool(self, tool_name):
        try:
            entries = resolve_toolset(tool_name)
            # Validate the complete selection before mutating this agent's registry.
            staged = dict(self.function_map)
            for declaration, func in entries:
                name = self._extract_tool_function_name(declaration)
                self._validate_tool_function_name(name, tool_name, "declaration")
                existing = staged.get(name)
                if existing is not None and existing is not func:
                    raise ValueError(f"Tool function name {name!r} is declared by multiple callables.")
                staged[name] = func
            for declaration, func in entries:
                self.register_external_tool(declaration, func)
                if self._extract_tool_function_name(declaration) == "switch_execution_device":
                    from src.remote_workspace.device_state import device_state
                    device_state(self.agent)
            if tool_name == "subagent_tools":
                from .subagent_tools import inject_subagent_roles_into_declarations
                self.add_prepare_hook(inject_subagent_roles_into_declarations)
                self.tool_declarations = inject_subagent_roles_into_declarations(self.agent, self.tool_declarations)

        except ImportError as e:
            raise ToolLoadError(f"Error loading tool module {tool_name}: {e}") from e
        except ValueError:
            raise
        except ToolLoadError:
            raise
        except Exception as e:
            raise ToolLoadError(f"Error processing tool module {tool_name}: {e}") from e

    def register_external_tool(self, declaration, func):
        if not isinstance(declaration, dict):
            raise ToolLoadError("External tool declaration must be an object.")
        if not callable(func):
            raise ToolLoadError("External tool function must be callable.")

        func_name = self._extract_tool_function_name(declaration)
        self._validate_tool_function_name(func_name, "external", "declaration")
        existing_func = self.function_map.get(func_name)
        if existing_func is not None and existing_func is not func:
            raise ValueError(f"Tool function name {func_name!r} is declared by multiple callables.")
        if existing_func is None:
            self.tool_declarations.append(apply_tool_prompt(declaration, self.prompt_overrides))
        self.function_map[func_name] = func
        self.tool_concurrency_modes[func_name] = resolve_tool_concurrency_mode(func, func_name, declaration=declaration)

    def register_deferred_tool(self, declaration, func):
        if not isinstance(declaration, dict) or not callable(func):
            raise ToolLoadError("Deferred tool requires declaration object and callable.")
        func_name = self._extract_tool_function_name(declaration)
        self._validate_tool_function_name(func_name, "deferred", "declaration")
        existing_func = self.function_map.get(func_name)
        if existing_func is not None and existing_func is not func:
            raise ValueError(f"Tool function name {func_name!r} is declared by multiple callables.")
        applied = apply_tool_prompt(declaration, self.prompt_overrides)
        self.deferred_declarations[func_name] = applied
        self.function_map[func_name] = func
        self.tool_concurrency_modes[func_name] = resolve_tool_concurrency_mode(func, func_name, declaration=declaration)
        return applied

    def get_tool_concurrency_mode(self, tool_name: str) -> ConcurrencyMode:
        if tool_name in self.tool_concurrency_modes:
            return self.tool_concurrency_modes[tool_name]
        return resolve_tool_concurrency_mode(self.function_map.get(tool_name), tool_name)

    def promote_deferred_tools(self, names) -> list[str]:
        existing = {self._extract_tool_function_name(d) for d in self.tool_declarations}
        promoted = []
        for name in names:
            decl = self.deferred_declarations.get(name)
            if decl is not None and name not in existing:
                self.tool_declarations.append(decl)
                existing.add(name)
                promoted.append(name)
        return promoted

    @staticmethod
    def _extract_tool_function_name(declaration):
        if "function" in declaration and isinstance(declaration["function"], dict):
            return declaration["function"].get("name")
        return declaration.get("name")

    @classmethod
    def _validate_tool_function_name(cls, func_name, tool_name, declaration_name):
        if not isinstance(func_name, str) or not func_name.strip():
            raise ValueError(f"Tool declaration {tool_name}.{declaration_name} has an empty function name.")
        if not cls._TOOL_FUNCTION_NAME_RE.fullmatch(func_name):
            raise ValueError(
                f"Tool declaration {tool_name}.{declaration_name} uses invalid function name {func_name!r}. "
                "Function names must match ^[a-zA-Z0-9_-]+$."
            )

    def execute_tool(self, name, args):
        return self.execute_tool_result(name, args).model_output()

    def execute_tool_result(self, name, args):
        from src.remote_workspace.device_state import execution_operation
        try:
            with execution_operation(self.agent, name):
                return self._execute_tool_result(name, args)
        except Exception as exc:
            return build_error_result("exception", tool_name=name, error=f"{type(exc).__name__}: {exc}")

    def _execute_tool_result(self, name, args):
        cancel_source = cancel_source_from_agent(self.agent)
        try:
            raise_if_cancel_requested(cancel_source)
        except CancellationRequested as exc:
            return build_error_result("stopped", tool_name=name, error=str(exc))

        if name not in self.function_map:
            return build_error_result("error", tool_name=name, error=f"Tool {name} not found.")

        func = self.function_map[name]
        if name in TASK_CONTROL_TOOLS:
            return normalize_tool_execution_result(invoke_tool_function(func, args, agent=self.agent), tool_name=name)
        from .tool_arg_validation import (
            ToolRetryableError,
            lookup_tool_parameter_schema,
            validate_tool_arguments,
        )
        schema = lookup_tool_parameter_schema(self.tool_declarations, self.deferred_declarations, name)
        if isinstance(args, dict):
            args, val_error = validate_tool_arguments(name, args, schema)
            if val_error:
                count, exceeded = self._retry_tracker.record_failure(name)
                suffix = f" (retry limit {self._retry_tracker.max_retries} reached; stop retrying this tool)" if exceeded else f" (retry {count}/{self._retry_tracker.max_retries})"
                return build_error_result(
                    "blocked" if exceeded else "invalid_arguments",
                    tool_name=name,
                    error=val_error + suffix,
                    result={"retryable": not exceeded, "retry_count": count, "max_retries": self._retry_tracker.max_retries},
                )
        try:
            timeout_seconds = resolve_tool_timeout_seconds(
                config=getattr(self.agent, "config", None), name=name, func=func,
            )
        except ToolTimeoutConfigError as exc:
            return build_error_result("error", tool_name=name, error=str(exc))

        def dispatch():
            # Keep remote calls inside the same resumable lifetime as local tools.
            try:
                remote_handled, remote_result = dispatch_remote_workspace_tool(
                    self.agent, name, args, timeout_seconds=timeout_seconds,
                    cancel_source=cancel_source_from_agent(self.agent),
                )
                result = remote_result if remote_handled else invoke_tool_function(func, args, agent=self.agent)
            except ToolRetryableError as exc:
                count, exceeded = self._retry_tracker.record_failure(name)
                return {
                    "status": "blocked" if exceeded else "invalid_arguments",
                    "retryable": not exceeded,
                    "retry_count": count,
                    "max_retries": self._retry_tracker.max_retries,
                    "error": f"{exc} (retry {count}/{self._retry_tracker.max_retries})",
                }
            self._retry_tracker.record_success(name)
            return result

        dispatch.__name__ = name
        result = execute_local_tool_function(
            func=dispatch, args={}, agent=self.agent, tool_name=name,
            timeout_seconds=timeout_seconds, cancel_source=cancel_source,
            exclusive_key=resolve_tool_exclusive_key(func, name),
        )
        if (
            result.status in {"running", "cancellation_failed"}
            or (result.status == "blocked" and isinstance(result.result, dict) and result.result.get("existing_task_id"))
        ):
            if self.promote_deferred_tools(TASK_CONTROL_TOOLS.keys()) and self.agent is not None:
                setattr(self.agent, "_agentpark_tool_registry_changed", True)
        return result

    def execute_tool_call(self, call):
        if not isinstance(call, ToolCallEnvelope):
            raise TypeError("execute_tool_call requires a ToolCallEnvelope")
        event_callback = self._resolve_tool_event_callback()
        node_cancel_source = cancel_source_from_agent(self.agent)
        call_cancel_event = self._begin_tool_call_cancellation(call.call_id)
        combined_cancel_source = combine_cancel_sources(node_cancel_source, call_cancel_event)
        started_at = now_monotonic()
        try:
            checkpoint = getattr(self.agent, "_record_tool_call_started", None)
            if callable(checkpoint):
                checkpoint(call)
            emit_tool_event(event_callback, build_tool_call_start(call))
            with tool_call_cancellation_scope(combined_cancel_source), tool_call_id_scope(call.call_id):
                host = getattr(self.agent, "_agentpark_host", None)
                effective_call, pre_result = run_pre_tool_use_for_call(
                    self.agent, host, call,
                    tool_declarations=self.tool_declarations, deferred_declarations=self.deferred_declarations,
                )
                if pre_result is not None:
                    tool_result = pre_result
                elif host is not None and host.authorize_tool_call(effective_call, self.function_map.get(effective_call.name)) is not True:
                    tool_result = build_error_result(
                        "permission_denied", tool_name=effective_call.name, error="Tool call denied by the client.",
                        result={"status": "permission_denied", "declined": True, "declined_by": "user", "reason": "Tool call denied by the client."},
                    )
                elif effective_call.name in TASK_CONTROL_TOOLS:
                    tool_result = self.execute_tool_result(effective_call.name, effective_call.arguments)
                else:
                    try:
                        with acquire_reserved_rw_ticket(combined_cancel_source):
                            tool_result = self.execute_tool_result(effective_call.name, effective_call.arguments)
                    except CancellationRequested as exc:
                        tool_result = build_error_result("stopped", tool_name=effective_call.name, error=str(exc))
            if tool_result.status == "stopped" and is_cancel_requested(call_cancel_event) and not is_cancel_requested(node_cancel_source):
                stop_reason = getattr(call_cancel_event, "reason", "") or ""
                tool_result = build_user_stopped_result(tool_name=call.name, reason=stop_reason)
            processed = process_tool_result_outcome(tool_result.model_output())
            materialized = materialize_tool_images(self.agent, tool_name=call.name, call_id=call.call_id, outcome=processed)
            cleaned_result = materialized.cleaned_result
            status, error = tool_result.status, tool_result.error
            finish_checkpoint = getattr(self.agent, "_record_tool_call_finished", None)
            if callable(finish_checkpoint) and status != "running":
                finish_checkpoint(call, status=status, error=error)
            event_feedback = emit_tool_event(
                event_callback,
                build_tool_call_end(
                    call, status=status, duration_ms=elapsed_ms(started_at), error=error,
                    result=cleaned_result, diagnostics=materialized.diagnostics, tool_images=materialized.tool_images,
                ),
            )
            cleaned_result = _attach_memory_persistence_warning(cleaned_result, event_feedback)
            model_output = ensure_json_text(cleaned_result)
            if status == "running" and isinstance(tool_result.result, dict) and tool_result.result.get("task_id"):
                from .tool_tasks import task_registry_for
                task = task_registry_for(self.agent).get(tool_result.result["task_id"])

                def completed(final_result):
                    final = process_tool_result_outcome(final_result.model_output())
                    final_mat = materialize_tool_images(self.agent, tool_name=call.name, call_id=call.call_id, outcome=final)
                    if callable(finish_checkpoint):
                        finish_checkpoint(call, status=final_result.status, error=final_result.error)
                    emit_tool_event(event_callback, build_tool_call_end(
                        call, status=final_result.status, duration_ms=elapsed_ms(started_at),
                        error=final_result.error, result=final_mat.cleaned_result,
                        diagnostics=final_mat.diagnostics, tool_images=final_mat.tool_images,
                    ))

                task.on_completed(completed)
            return ToolCallExecution(
                func_name=call.name, call_id=call.call_id, cleaned_result=model_output,
                images=materialized.images, status=status, error=error, diagnostics=materialized.diagnostics,
            )
        finally:
            self._end_tool_call_cancellation(call.call_id, call_cancel_event)

    execute_tool_call._acquires_reserved_rw_ticket = True

    def _begin_tool_call_cancellation(self, call_id):
        callback = getattr(self.agent, "_agentpark_begin_tool_call_cancellation", None)
        if callable(callback):
            return callback(call_id)
        return threading.Event()

    def _end_tool_call_cancellation(self, call_id, event):
        callback = getattr(self.agent, "_agentpark_end_tool_call_cancellation", None)
        if callable(callback):
            callback(call_id, event)

    def _resolve_tool_event_callback(self):
        callback = getattr(self.agent, "tool_event_callback", None)
        if callable(callback):
            return callback
        return None

    def run_task(self, task, use_preflight=None):
        if use_preflight is None:
            use_preflight = bool(self.preflight_enabled)

        if use_preflight:
            self._run_preflight(task)

        self.agent.Message("user", f"Mission Start.\n\n{task}")
        return self._send_with_optional_kwargs(run_tools=True)

    def _run_preflight(self, task, max_attempts=2):
        preflight_tools = self._filter_tool_declarations(self._PREFLIGHT_TOOL_NAMES)

        start_len = len(self.agent.messages)
        prompt = self._build_preflight_prompt(task, strict=False)
        self.agent.Message("user", prompt)
        self._send_with_optional_kwargs(tools=preflight_tools, run_tools=True)

        attempts = 1
        while attempts < max_attempts and not self._has_tool_activity_since(start_len):
            self.agent.Message("user", self._build_preflight_prompt(task, strict=True))
            self._send_with_optional_kwargs(tools=preflight_tools, run_tools=True)
            attempts += 1

    def _send_with_optional_kwargs(self, tools=None, run_tools=None):
        from src.tool_contracts import send_registered_agent

        return send_registered_agent(self.agent, tools=tools, run_tools=run_tools)

    def _has_tool_activity_since(self, start_index):
        for msg in self.agent.messages[start_index:]:
            if msg.get("role") in ("function", "tool"):
                return True
            if msg.get("tool_calls"):
                return True
            if msg.get("function_call"):
                return True
            if msg.get("parts"):
                parts = msg.get("parts")
                if isinstance(parts, list):
                    for part in parts:
                        if isinstance(part, dict) and "functionCall" in part:
                            return True
        return False

    def _build_preflight_prompt(self, task, strict=False):
        base = (
            "Before you start executing the task, you must first enter an information-gathering phase.\n"
            "Requirements:\n"
            "1) Use function tools to collect key information (prefer read-only tools: read_file/rg_list_files/rg_search_text; use execute_console_command only when necessary).\n"
            "2) Parallelize independent function calls directly.\n"
            "3) After gathering, output exactly one JSON object (no code fences, no explanations) containing: facts/assumptions/open_questions/plan.\n"
            "4) Do not deliver the final result in this phase.\n\n"
            f"Task: {task}\n"
        )
        prefix = "You did not call any tools as required. You must call at least one tool before outputting the JSON.\n\n" if strict else ""
        return prefix + base

    def add_prepare_hook(self, hook) -> None:
        if callable(hook) and hook not in self._prepare_hooks:
            self._prepare_hooks.append(hook)

    def prepare_tool_declarations(self, declarations=None) -> list:
        from .tool_arg_validation import apply_prepare_tool_hooks
        base = self.tool_declarations if declarations is None else declarations
        return apply_prepare_tool_hooks(self.agent, base, self._prepare_hooks)

    def _filter_tool_declarations(self, allowed_names):
        allowed = allowed_names if isinstance(allowed_names, set) else set(allowed_names or [])
        return [d for d in (self.tool_declarations or []) if isinstance(d, dict) and self._extract_tool_function_name(d) in allowed]

    def process_tool_result(self, tool_result):
        return process_tool_result(tool_result)

    def _resize_base64_image(self, base64_string, max_size=(1024, 1024)):
        from .tool_result_processing import resize_base64_image
        return resize_base64_image(base64_string, max_size=max_size)
