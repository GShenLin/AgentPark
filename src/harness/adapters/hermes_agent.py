from __future__ import annotations

import json

from src.harness.jsonl_process import JsonlProcess
from src.harness.user_inputs import take_user_inputs
from .resident import ResidentCliAdapter
from .cli_session import read_event, string_field, write_json
from .hermes_bridge import launch_path
from .hermes_protocol import PROTOCOL_VERSION


class HermesEvents:
    def __init__(self, events):
        self.events = events
        self.result: str | None = None
        self.message_id = ""
        self.messages: dict[str, str] = {}

    def handle(self, line: str) -> None:
        event = read_event(line)
        if self.result is not None:
            raise ValueError("Hermes emitted an event after its result.")
        kind = event["type"]
        if kind == "text":
            self.events.text_delta(string_field(event, "text"))
        elif kind == "thinking":
            self.events.thinking_delta(string_field(event, "text"))
        elif kind == "assistant_message":
            message_id, text = string_field(event, "id"), string_field(event, "text")
            if not message_id or not text.strip() or message_id in self.messages:
                raise ValueError("Hermes assistant message requires a unique id and non-empty text.")
            self.events.assistant_message(message_id, text)
            self.messages[message_id] = text
        elif kind in {"tool_start", "tool_end"}:
            self.events.tool(call_id=string_field(event, "id"), name=string_field(event, "name"),
                             phase="running" if kind == "tool_start" else "completed",
                             value=event["arguments"] if kind == "tool_start" else event["output"],
                             error=event.get("error") is True)
        elif kind == "result":
            if self.events.started:
                raise ValueError("Hermes returned with unfinished tool calls.")
            text = string_field(event, "text")
            message_id = string_field(event, "message_id")
            if (text.strip() and self.messages.get(message_id) != text) or (not text.strip() and message_id):
                raise ValueError("Hermes result must reference its committed assistant message.")
            self.result, self.message_id = text, message_id
        elif kind == "error":
            raise RuntimeError(string_field(event, "message"))
        else:
            raise ValueError(f"Unknown Hermes runner event: {kind}")



class Adapter(ResidentCliAdapter):
    harness_id = "hermes_agent"

    def open(self, request, argv, env, options, events):
        home = request.state_dir / "home"
        home.mkdir(exist_ok=True)
        # Explicit home/config prevent personal profiles and credentials from selecting a different route.
        for name in ("HERMES_PROFILE", "HERMES_CONFIG", "HERMES_ENV", "HERMES_INSTALL_ROOT",
                     "HERMES_RUNTIME_DIR", "__HERMES_ACTIVATED", "PYTHONPATH", "PYTHONHOME"):
            env.pop(name, None)
        env.update(HERMES_HOME=str(home), PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
        write_json(home / "config.yaml", {
            "model": {"provider": "custom:agentpark", "default": request.binding.model_id},
            "providers": {"agentpark": {"name": "agentpark", "base_url": self.lease.base_url,
                "api_mode": "codex_responses", "key_env": "AGENTPARK_HARNESS_TOKEN",
                "default_model": request.binding.model_id, "models": [request.binding.model_id],
                "discover_models": False}},
            "terminal": {"backend": "local", "cwd": request.cwd},
            # AgentPark owns node names. Attaching native storage must not start
            # Hermes's separate background model request for a CLI session title.
            "auxiliary": {"title_generation": {"enabled": False}},
        })
        runner = launch_path(request.state_dir)
        self.client = JsonlProcess([*argv, str(runner)], cwd=request.cwd, env=env,
            cancel_source=request.cancel_source)
        self.client.send({"type": "initialize", "protocol_version": PROTOCOL_VERSION, "model": request.binding.model_id,
            "base_url": self.lease.base_url, "instruction": request.instruction,
            "state_dir": str(request.state_dir),
            "reasoning_effort": request.reasoning_effort})
        frame = self.client.receive()
        if frame.get("type") != "ready":
            raise RuntimeError(f"Hermes initialization failed: {frame}")
        if type(frame.get("protocol_version")) is not int or frame["protocol_version"] != PROTOCOL_VERSION:
            raise RuntimeError(f"Hermes bridge protocol mismatch: host={PROTOCOL_VERSION}, runner={frame.get('protocol_version')}")

    def turn(self, text, request, events):
        parser = HermesEvents(events)
        accepting_input = True

        def forward_inputs():
            if accepting_input and request.consume_user_inputs is not None:
                for text in take_user_inputs(request.consume_user_inputs):
                    self.client.send({"type": "redirect", "text": text})

        self.client.send({"type": "turn", "text": text})
        while parser.result is None:
            frame = self.client.receive(on_poll=forward_inputs)
            if frame.get("type") == "input_barrier":
                if not accepting_input:
                    raise ValueError("Hermes repeated its input completion fence.")
                # Pipe order fences every submitted redirect before completion.
                # Messages arriving after this fence stay queued for the next turn.
                forward_inputs()
                accepting_input = False
                self.client.send({"type": "input_settled"})
            elif frame.get("type") == "input_resumed":
                if accepting_input:
                    raise ValueError("Hermes resumed input without a completion fence.")
                accepting_input = True
            else:
                parser.handle(json.dumps(frame, ensure_ascii=False))
        return events.done(parser.result, message_id=parser.message_id)
