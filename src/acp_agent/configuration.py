"""ACP controls for AgentPark's standalone native Agent."""
from __future__ import annotations

from urllib.parse import quote

from nodes.agent_node_contract import AGENT_CONFIG_DEFAULTS, AGENT_CONFIG_SCHEMA
from nodes.agent_node_modes import MODE_CHAT, MODE_FIELDS
from src.config_loader import ConfigLoader
from src.local_model_bindings import project_creation_fields
from src.node_storage.node_config_schema import validate_node_config_fields
from src.provider_feature_matrix import build_provider_feature_matrix
from src.provider_limits.model_snapshot import read_account_model_ids
from src.provider_models import DiscoveredModel, provider_model_ids, resolve_provider_model
from src.providers.parameter_mapping import PROVIDER_PARAMETER_MAPPINGS
from src.switch_utils import SWITCH_VALUES


_MODES = {item["value"]: item["label"].title() for item in AGENT_CONFIG_SCHEMA["collaboration_mode"]["options"]}
_PARAMETERS = {
    "thinking": "Thinking",
    "reasoning_effort": "Reasoning effort",
    "reasoning_summary": "Reasoning summary",
    "web_search": "Web search",
}
_DEFAULT = "provider_default"
_UNBOUND = "unbound"


def _model_id(provider: str, model: str) -> str:
    # Preserve namespaced model IDs such as vendor/model verbatim.
    return f"{quote(provider, safe='')}/{model}"


def _options(names: dict[str, str]) -> list[dict]:
    return [{"value": key, "name": name} for key, name in names.items()]


def _select(key: str, name: str, category: str, current: str, options: list[dict]) -> dict:
    return {"type": "select", "id": key, "name": name, "category": category,
            "currentValue": current, "options": options}


def _parameter_choices(provider: dict, model: str) -> dict[str, dict[str, str]]:
    # Match native Agent invocation. Some providers change the available
    # reasoning settings by model family, even under one provider ID.
    kind = provider["type"]
    features = build_provider_feature_matrix({
        **provider, "model": model, "type": "openai" if kind == "agnes" else kind,
    })
    choices = {}
    for key in _PARAMETERS:
        feature = features[key]
        if not feature["supported"]:
            continue
        values = feature["values"]
        if key in ("thinking", "web_search"):
            # node_agent_config parses these switches with allow_auto=False.
            values = [value for value in values if value in SWITCH_VALUES]
        variants = {_DEFAULT: "Provider default"} if key == "reasoning_summary" else {}
        variants.update((value, value.title()) for value in values)
        if variants:
            choices[key] = variants
    return choices


def _parameter_default(key: str, variants: dict[str, str]) -> str:
    if len(variants) == 1:
        return next(iter(variants))
    return _DEFAULT if key == "reasoning_summary" else AGENT_CONFIG_DEFAULTS[key]


def _initial_parameter(fields: dict, key: str, variants: dict[str, str]) -> str:
    value = fields.get(key, _parameter_default(key, variants))
    return _DEFAULT if value == "" and key == "reasoning_summary" else value


def native_defaults() -> dict:
    """Copy new Agent chat settings once. The client supplies the local workspace."""
    fields = project_creation_fields()
    keys = MODE_FIELDS[MODE_CHAT] | {"model"}
    defaults = {key: fields[key] for key in keys if key in fields}
    validate_node_config_fields(defaults, "AgentPark ACP defaults")
    return defaults


class NoChatProvidersError(ValueError):
    """Raised when no chat-capable provider with models is configured."""


class Configuration:
    """Session defaults and one fresh view of the provider catalog per operation."""

    def __init__(self, defaults: dict):
        self.defaults = defaults
        self.providers = ConfigLoader().get_provider_catalog(include_discovery_binding=True)
        account_models = read_account_model_ids(self.providers)
        self.models: dict[str, tuple[str, str]] = {}
        self.discovered: dict[str, DiscoveredModel] = {}
        self.groups = []
        for pid, provider in self.providers.items():
            if MODE_CHAT not in provider["supportmode"]:
                continue
            if not pid.strip() or pid != pid.strip():
                raise ValueError("AgentPark provider IDs must be nonempty without surrounding whitespace.")
            mapping = PROVIDER_PARAMETER_MAPPINGS.get(provider["type"])
            if mapping is None or not mapping.supports_send:
                raise ValueError(f"Provider {pid!r} cannot run native Agent chat.")
            options = {}
            configured = dict.fromkeys(provider_model_ids(provider))
            for model in configured | dict.fromkeys(account_models.get(pid, [])):
                value = _model_id(pid, model)
                self.models[value] = (pid, model)
                options[value] = model
                if model not in configured:
                    self.discovered[value] = DiscoveredModel(pid, model, tuple(provider["discovery_binding"]))
            if options:
                self.groups.append({"group": f"provider:{pid}", "name": pid, "options": _options(options)})
        if not self.models:
            raise NoChatProvidersError("Configure a chat provider with at least one model in AgentPark.")

    def choices(self, model_id: str) -> dict[str, dict[str, str]]:
        if model_id == _UNBOUND:
            return {}
        if model_id not in self.models:
            raise ValueError(f"AgentPark chat model is not available: {model_id!r}.")
        provider, model = self.models[model_id]
        return _parameter_choices(self.providers[provider], model)

    def initial(self) -> dict:
        fields = self.defaults
        pid, requested = fields.get("provider_id", ""), fields.get("model", "")
        if not isinstance(pid, str) or not isinstance(requested, str):
            raise ValueError("Agent provider_id and model must be strings.")
        if not pid and requested:
            raise ValueError("An Agent model requires a provider_id.")
        model_id = _UNBOUND
        if pid:
            if pid not in self.providers:
                raise ValueError(f"AgentPark provider {pid!r} is not configured.")
            model = resolve_provider_model({**self.providers[pid], "id": pid}, requested)
            model_id = _model_id(pid, model)
        mode = fields.get("collaboration_mode", AGENT_CONFIG_DEFAULTS["collaboration_mode"])
        state = {"model": model_id, "mode": mode}
        for key, variants in self.choices(model_id).items():
            state[key] = _initial_parameter(fields, key, variants)
        self.validate(state)
        return state

    def validate(self, state: dict) -> dict[str, dict[str, str]]:
        if not isinstance(state, dict) or not all(isinstance(item, str) for item in state.values()):
            raise ValueError("AgentPark ACP selections must be a map of string IDs to string values.")
        if state.get("mode") not in _MODES:
            raise ValueError("Unsupported AgentPark collaboration mode.")
        model = state.get("model", "")
        if model == _UNBOUND and self.defaults.get("provider_id"):
            raise ValueError("This Agent has a configured provider. Select its model explicitly.")
        choices = self.choices(model)
        if set(state) != {"mode", "model", *choices}:
            raise ValueError("The selected options do not match this AgentPark model.")
        for key, variants in choices.items():
            if state[key] not in variants:
                raise ValueError(f"Invalid {key} for {model}: {state[key]!r}.")
        return choices

    def selected(self, selections: dict) -> dict:
        """Apply saved controls in dependency order, before a session is created."""
        order = ("model", "mode", *_PARAMETERS)
        if not isinstance(selections, dict) or set(selections).difference(order):
            raise ValueError("Expected a map of advertised AgentPark selections.")
        state = self.initial()
        for key in order:
            if key in selections:
                state = self.change(state, key, selections[key])
        return state

    def change(self, state: dict, config_id: str, value: object) -> dict:
        self.validate(state)
        if not isinstance(config_id, str) or config_id not in state or not isinstance(value, str):
            raise ValueError("Expected an advertised AgentPark select option and a string value.")
        if value == state[config_id]:
            return dict(state)
        if config_id == "model":
            if value == _UNBOUND:
                raise ValueError("Select a configured AgentPark model.")
            # Model changes retain compatible parameters only. A parameter
            # newly introduced by the model starts at its native default.
            updated = {"mode": state["mode"], "model": value}
            for key, variants in self.choices(value).items():
                if state["model"] == _UNBOUND:
                    updated[key] = _initial_parameter(self.defaults, key, variants)
                elif state.get(key) in variants:
                    updated[key] = state[key]
                else:
                    updated[key] = _parameter_default(key, variants)
        else:
            updated = {**state, config_id: value}
        self.validate(updated)
        return updated

    def describe(self, state: dict) -> dict:
        choices = self.validate(state)
        fields = []
        groups = list(self.groups)
        if state["model"] == _UNBOUND:
            groups.insert(0, {"group": "unbound", "name": "AgentPark",
                              "options": _options({_UNBOUND: "Select a model to start"})})
        fields.append(_select("model", "Model", "model", state["model"], groups))
        fields.append(_select("mode", "Collaboration mode", "mode", state["mode"], _options(_MODES)))
        for key, variants in choices.items():
            category = "thought_level" if key == "reasoning_effort" else "model_config"
            fields.append(_select(key, _PARAMETERS[key], category, state[key], _options(variants)))
        return {"configOptions": fields, "modes": {
            "currentModeId": state["mode"],
            "availableModes": [{"id": key, "name": name} for key, name in _MODES.items()],
        }}

    def resolve(self, state: dict, *, graph_id: str, session_id: str, cwd: str) -> dict:
        choices = self.validate(state)
        if state["model"] == _UNBOUND:
            raise ValueError("Select a chat model or configure new Agent defaults in AgentPark before prompting.")
        provider_id, model = self.models[state["model"]]
        config = dict(self.defaults)
        config.update(type_id="agent_node", node_id=f"acp-{session_id}", graph_id=graph_id,
                      working_path=cwd, provider_id=provider_id, model=model, collaboration_mode=state["mode"])
        for key in _PARAMETERS:
            if key in choices:
                config[key] = "" if state[key] == _DEFAULT else state[key]
            else:
                config.pop(key, None)
        return config
