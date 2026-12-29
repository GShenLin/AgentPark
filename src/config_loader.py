import copy
import json
import os

from src.file_transaction import atomic_write_text, run_with_interprocess_lock
from src.provider_feature_matrix import build_provider_feature_matrix
from src.doubao_reasoning_effort import require_doubao_reasoning_effort
from src.deepseek_provider_config import validate_deepseek_provider_config
from src.grok_reasoning_effort import require_grok_reasoning_effort
from src.provider_api_key_store import api_key_store_path, resolve_provider_credential_references
from src.provider_auth.store import get_account, get_active_account_id
from src.provider_auth.kimi_oauth import refresh_authorization as refresh_kimi_authorization
from src.provider_auth.xai_oauth import refresh_authorization as refresh_xai_authorization
from src.provider_auth.anthropic_oauth import refresh_authorization as refresh_anthropic_authorization
from src.provider_auth.deepseek_oauth import read_account_credential as read_deepseek_account_credential
from src.provider_auth.ark_oauth import resolve_doubao_oauth_api_key
from src.responses_provider_config import validate_responses_provider_config
from src.provider_order import provider_ids_in_display_order
from src.provider_models import provider_model_ids
from src.official_providers import build_official_provider_config, build_official_providers, get_official_provider_spec
from src.alpha_matting_contract import (
    ALPHA_MATTING_PROVIDER_TYPE,
    validate_alpha_matting_provider_config,
)
from .workspace_settings import get_workspace_root


class ProviderNotFoundError(ValueError):
    def __init__(self, provider_id: str):
        self.provider_id = provider_id
        super().__init__(f"Provider '{provider_id}' not found in configuration")


class ConfigLoader:
    CONFIG_PATH_ENV = "AGENTPARK_CONFIG_PATH"
    PROVIDER_UNSUPPORTED_CONFIG_KEYS = {
        "anthropic_beta",
        "claudeThinkingBudgetTokens",
        "claudeWebSearchAllowedCallers",
        "claudeWebSearchAllowedDomains",
        "claudeWebSearchBlockedDomains",
        "claudeWebSearchMaxUses",
        "claudeWebSearchResponseInclusion",
        "claudeWebSearchToolType",
        "claudeWebSearchUserLocation",
        "clear_thinking",
        "debug_sse",
        "debugSse",
        "default_instructions",
        "default_instructions_text",
        "do_sample",
        "contentGenerationMaxWaitSec",
        "contentGenerationPollIntervalSec",
        "image_model",
        "image_size",
        "imageModel",
        "imageModelId",
        "max_retries",
        "max_tokens",
        "reasoning_effort",
        "retry_delay_sec",
        "response_format",
        "responsesContinuationMode",
        "responses_continuation_mode",
        "responses_parallel_tool_calls",
        "responses_tool_choice",
        "tool_choice",
        "tool_stream",
        "web_search_limit",
        "web_search_max_keyword",
        "web_search_sources",
        "task_status_base_url",
        "video_change_person_mode",
        "videoChangePersonCheckImage",
        "videoChangePersonMaxWaitSec",
        "videoChangePersonMode",
        "videoChangePersonPollIntervalSec",
        "videoModel",
        "videoModelId",
        "video_model",
        "wan_animate_mix_mode",
    }

    def _resolve_provider_config_path(self, *, initialize: bool = False) -> str:
        explicit_path = str(os.environ.get(self.CONFIG_PATH_ENV) or "").strip()
        if explicit_path:
            resolved = os.path.abspath(explicit_path)
            if not os.path.isfile(resolved):
                raise FileNotFoundError(
                    f"Config file from {self.CONFIG_PATH_ENV} not found: {resolved}"
                )
            return resolved

        runtime_root = get_workspace_root()
        candidates = [
            os.path.join(runtime_root, "config", "modelProvider.json"),
            os.path.join(os.getcwd(), "config", "modelProvider.json"),
        ]
        for candidate in candidates:
            if os.path.isfile(candidate):
                return candidate
        if not initialize:
            raise FileNotFoundError(f"Config file not found. Checked: {candidates}")

        target = candidates[0]

        def initialize_catalog() -> str:
            if not os.path.lexists(target):
                atomic_write_text(target, '{"providers": {}}\n', encoding="utf-8")
            return target

        return run_with_interprocess_lock(target + ".lock", initialize_catalog)

    def get_provider_config_path(self, *, initialize: bool = False) -> str:
        return self._resolve_provider_config_path(initialize=initialize)

    def _resolve_workspace_config_path(self, provider_config_path):
        explicit_path = str(os.environ.get(self.CONFIG_PATH_ENV) or "").strip()
        if explicit_path:
            candidate = os.path.join(os.path.dirname(os.path.abspath(provider_config_path)), "config.json")
            return candidate if os.path.isfile(candidate) else ""

        runtime_root = get_workspace_root()
        candidates = [
            os.path.join(runtime_root, "config", "config.json"),
            os.path.join(os.getcwd(), "config", "config.json"),
        ]
        for candidate in candidates:
            if os.path.isfile(candidate):
                return candidate
        return ""

    def _load_workspace_config(self, provider_config_path):
        path = self._resolve_workspace_config_path(provider_config_path)
        if not path:
            return {}
        with open(path, "r", encoding="utf-8") as f:
            payload = json.load(f)
        if not isinstance(payload, dict):
            raise ValueError("config/config.json must contain a top-level object.")
        return payload

    def _validate_support_modes(self, provider_name, value):
        if value is None:
            return []
        if not isinstance(value, list):
            raise ValueError(
                f"Provider '{provider_name}' has invalid supportmode; expected an array."
            )
        modes = []
        seen = set()
        for item in value:
            if not isinstance(item, str) or not item.strip():
                raise ValueError(
                    f"Provider '{provider_name}' has invalid supportmode; expected non-empty strings."
                )
            text = item.strip()
            if text in seen:
                raise ValueError(
                    f"Provider '{provider_name}' has invalid supportmode; duplicate value: {text}."
                )
            seen.add(text)
            modes.append(text)
        return modes

    def _validate_timeout_ms(self, provider_name, value, field_name="timeoutMs"):
        if not isinstance(value, int) or isinstance(value, bool) or value < 1:
            raise ValueError(
                f"Provider '{provider_name}' has invalid {field_name}; expected a positive integer."
            )
        return value

    def _validate_optional_positive_int(self, provider_name, field_name, value):
        if value is None:
            return None
        if not isinstance(value, int) or isinstance(value, bool) or value < 1:
            raise ValueError(
                f"Provider '{provider_name}' has invalid {field_name}; expected a positive integer."
            )
        return value

    def _validate_provider_config(self, provider_name, payload, require_api_key):
        if not isinstance(payload, dict):
            raise ValueError(
                f"Provider '{provider_name}' configuration must be an object."
            )

        provider = copy.deepcopy(payload)
        raw_models = provider.get("models")
        if raw_models is not None and not isinstance(raw_models, list):
            raise ValueError(
                f"Provider '{provider_name}' has invalid models; expected an array of model IDs."
            )
        raw_model_list = raw_models if isinstance(raw_models, list) else provider.get("model")
        if isinstance(raw_models, list) or isinstance(provider.get("model"), list):
            seen_models = set()
            for index, model_id in enumerate(raw_model_list):
                if not isinstance(model_id, str) or not model_id.strip():
                    raise ValueError(
                        f"Provider '{provider_name}' has invalid model ID at index {index}; "
                        "expected a non-empty string."
                    )
                normalized_model_id = model_id.strip()
                if normalized_model_id in seen_models:
                    raise ValueError(
                        f"Provider '{provider_name}' has duplicate model ID: {normalized_model_id}."
                    )
                seen_models.add(normalized_model_id)
            models = provider_model_ids(provider)
            if not models:
                raise ValueError(f"Provider '{provider_name}' must declare at least one model ID.")
            provider["models"] = models
            raw_model = provider.get("model")
            if raw_model is None or isinstance(raw_model, list) or not str(raw_model).strip():
                provider["model"] = models[0]
            elif str(raw_model).strip() not in models:
                raise ValueError(
                    f"Provider '{provider_name}' model must be one of the configured models."
                )
        unsupported_keys = sorted(key for key in self.PROVIDER_UNSUPPORTED_CONFIG_KEYS if key in provider)
        if unsupported_keys:
            joined = ", ".join(unsupported_keys)
            raise ValueError(
                f"Provider '{provider_name}' uses unsupported config field(s): {joined}."
            )
        raw_provider_type = provider.get("type")
        provider_type = ""
        if raw_provider_type not in (None, ""):
            if not isinstance(raw_provider_type, str):
                raise ValueError(
                    f"Provider '{provider_name}' has invalid type; expected a lowercase string."
                )
            provider_type = raw_provider_type.strip()
            if not provider_type or provider_type != provider_type.lower():
                raise ValueError(
                    f"Provider '{provider_name}' has invalid type; expected a lowercase string."
                )
            provider["type"] = provider_type
        if provider_type == "doubao":
            self._validate_doubao_reasoning_effort_fields(provider)
        if provider_type == "grok":
            self._validate_grok_reasoning_effort_fields(provider)
        if provider_type == "deepseek":
            validate_deepseek_provider_config(provider_name, provider)

        auth_mode = str(provider.get("authMode") or "api_key").strip().lower()
        if auth_mode not in {"api_key", "codex", "oauth", "chatgpt_plan", "none", "vertex_adc"}:
            raise ValueError(
                f"Provider '{provider_name}' has invalid authMode; "
                "expected 'api_key', 'oauth', 'codex', 'chatgpt_plan', 'vertex_adc', or 'none'."
            )
        if auth_mode == "vertex_adc" and provider_type != "gemini":
            raise ValueError(f"Provider '{provider_name}' can use authMode 'vertex_adc' only with type 'gemini'.")
        if auth_mode == "none" and provider_type != ALPHA_MATTING_PROVIDER_TYPE:
            raise ValueError(
                f"Provider '{provider_name}' can use authMode 'none' only with type '{ALPHA_MATTING_PROVIDER_TYPE}'."
            )
        if provider_type == ALPHA_MATTING_PROVIDER_TYPE and auth_mode != "none":
            raise ValueError(
                f"Provider '{provider_name}' with type '{ALPHA_MATTING_PROVIDER_TYPE}' must use authMode 'none'."
            )
        if auth_mode == "codex" and provider_type != "openai":
            raise ValueError(f"Provider '{provider_name}' can use authMode 'codex' only with type 'openai'.")
        if auth_mode == "oauth" and provider_type not in {"openai", "claude", "kimi", "grok", "deepseek", "doubao"}:
            raise ValueError(
                f"Provider '{provider_name}' does not have an OAuth protocol implementation; use an API-key account."
            )
        if "command" in provider:
            if not isinstance(provider.get("command"), str) or not provider["command"].strip():
                raise ValueError(
                    f"Provider '{provider_name}' has invalid command; expected a non-empty executable name or path."
                )
            provider["command"] = provider["command"].strip()

        provider["supportmode"] = self._validate_support_modes(
            provider_name, provider.get("supportmode")
        )
        if "private" not in provider:
            provider["private"] = False
        elif not isinstance(provider.get("private"), bool):
            raise ValueError(
                f"Provider '{provider_name}' has invalid private; expected a boolean."
            )

        if "timeoutMs" in provider:
            provider["timeoutMs"] = self._validate_timeout_ms(
                provider_name, provider.get("timeoutMs")
            )
        if "firstByteTimeoutMs" in provider:
            provider["firstByteTimeoutMs"] = self._validate_timeout_ms(
                provider_name, provider.get("firstByteTimeoutMs"), "firstByteTimeoutMs"
            )
        if "xApiKey" in provider:
            if not isinstance(provider.get("xApiKey"), str):
                raise ValueError(
                    f"Provider '{provider_name}' has invalid xApiKey; expected a string."
                )
            provider["xApiKey"] = provider["xApiKey"].strip()
        if "modelsUrl" in provider:
            if not isinstance(provider.get("modelsUrl"), str):
                raise ValueError(
                    f"Provider '{provider_name}' has invalid modelsUrl; expected a string."
                )
            provider["modelsUrl"] = provider["modelsUrl"].strip()
        for speech_key in (
            "speechAccessKeyId",
            "speechSecretAccessKey",
            "rtcAppId",
            "vertexProject",
            "vertexLocation",
            "googleCredentialsPath",
        ):
            if speech_key not in provider:
                continue
            if not isinstance(provider.get(speech_key), str):
                raise ValueError(
                    f"Provider '{provider_name}' has invalid {speech_key}; expected a string."
                )
            provider[speech_key] = provider[speech_key].strip()
        for pressure_key in ("concurrencyLimit", "rpmLimit", "tpmLimit"):
            if pressure_key in provider:
                pressure_value = self._validate_optional_positive_int(
                    provider_name,
                    pressure_key,
                    provider.get(pressure_key),
                )
                if pressure_value is None:
                    provider.pop(pressure_key, None)
                else:
                    provider[pressure_key] = pressure_value
        if "responsesApi" in provider and not isinstance(provider.get("responsesApi"), bool):
            raise ValueError(
                f"Provider '{provider_name}' has invalid responsesApi; expected a boolean."
            )
        if "responsesWebSocket" in provider and not isinstance(provider.get("responsesWebSocket"), bool):
            raise ValueError(
                f"Provider '{provider_name}' has invalid responsesWebSocket; expected a boolean."
            )
        if provider_type == "kimi" and provider.get("responsesApi") is True:
            raise ValueError(
                f"Provider '{provider_name}' has type 'kimi' but responsesApi=true; Kimi uses chat completions."
            )
        if "streamEnabled" not in provider:
            provider["streamEnabled"] = True
        elif not isinstance(provider["streamEnabled"], bool):
            raise ValueError(
                f"Provider '{provider_name}' has invalid streamEnabled; expected a boolean."
            )
        validate_responses_provider_config(provider_name, provider, provider_type)

        provider.pop("apiKeyEnv", None)
        provider.pop("resolvedAuthAccountId", None)
        stored_account = None
        if auth_mode == "none":
            forbidden_auth_fields = [
                key
                for key in ("apiKey", "authProvider", "authAccountId")
                if str(provider.get(key) or "").strip()
            ]
            if forbidden_auth_fields:
                raise ValueError(
                    f"Provider '{provider_name}' with authMode 'none' must not contain: "
                    f"{', '.join(forbidden_auth_fields)}."
                )
            provider["authMode"] = "none"
            provider.pop("apiKey", None)
            provider.pop("authProvider", None)
            provider.pop("authAccountId", None)
        elif auth_mode == "chatgpt_plan":
            from src.provider_auth.chatgpt_plan import RESOURCE
            if (provider_type != "openai" or not provider.get("authAccountId")
                    or provider.get("apiKey") or provider.get("authProvider")
                    or provider.get("baseUrl", RESOURCE).rstrip("/") != RESOURCE
                    or provider["supportmode"] != ["chat"] or provider.get("responsesApi") is not True
                    or provider.get("responsesWebSocket") or not provider["streamEnabled"]):
                raise ValueError(f"Provider '{provider_name}' requires a ChatGPT account and the streaming OpenAI Responses endpoint.")
            provider["baseUrl"] = RESOURCE
            provider["authMode"] = auth_mode
        elif auth_mode in {"codex", "oauth"}:
            if str(provider.get("apiKey") or "").strip():
                raise ValueError(f"Provider '{provider_name}' with authMode '{auth_mode}' must not contain apiKey.")
            provider["authMode"] = auth_mode
            default_auth_provider = {"claude": "anthropic", "grok": "xai"}.get(provider_type, provider_type)
            provider["authProvider"] = str(provider.get("authProvider") or default_auth_provider).strip().lower()
            account_id = str(provider.get("authAccountId") or "").strip() or get_active_account_id(provider["authProvider"])
            if account_id:
                provider["authAccountId"] = account_id
                provider["resolvedAuthAccountId"] = account_id
            provider.pop("apiKey", None)
            if provider_type == "openai":
                provider["baseUrl"] = "https://chatgpt.com/backend-api/codex"
        elif auth_mode == "vertex_adc":
            provider["authMode"] = "vertex_adc"
            provider.pop("apiKey", None)
            provider.pop("authProvider", None)
            provider.pop("authAccountId", None)
        else:
            provider["authMode"] = "api_key"
            provider["apiKey"] = str(provider.get("apiKey") or "").strip()
            default_auth_provider = {"claude": "anthropic", "grok": "xai"}.get(provider_type, provider_type)
            auth_provider_id = str(provider.get("authProvider") or default_auth_provider).strip().lower()
            stored_account = get_account(
                auth_provider_id,
                str(provider.get("authAccountId") or "").strip() or None,
            ) if auth_provider_id else None
            if stored_account and stored_account.kind == "api_key":
                provider["apiKey"] = str(stored_account.credential.get("apiKey") or "").strip()
                provider["authAccountId"] = stored_account.id
                provider["resolvedAuthAccountId"] = stored_account.id
                if stored_account.base_url and not str(provider.get("baseUrl") or "").strip():
                    provider["baseUrl"] = stored_account.base_url
        if require_api_key and auth_mode == "oauth" and provider_type == "kimi":
            oauth_credential = refresh_kimi_authorization(
                account_id=str(provider.get("authAccountId") or "").strip() or None
            )
            provider["apiKey"] = str(oauth_credential["accessToken"])
        if require_api_key and auth_mode == "oauth" and provider_type == "grok":
            oauth_credential = refresh_xai_authorization(
                account_id=str(provider.get("authAccountId") or "").strip() or None
            )
            provider["apiKey"] = str(oauth_credential["accessToken"])
        if require_api_key and auth_mode == "oauth" and provider_type == "claude":
            oauth_credential = refresh_anthropic_authorization(
                account_id=str(provider.get("authAccountId") or "").strip() or None
            )
            provider["apiKey"] = str(oauth_credential["accessToken"])
        if require_api_key and auth_mode == "oauth" and provider_type == "deepseek":
            oauth_credential = read_deepseek_account_credential(
                account_id=str(provider.get("authAccountId") or "").strip() or None
            )
            provider["apiKey"] = str(oauth_credential["accessToken"])
        if require_api_key and auth_mode == "oauth" and provider_type == "doubao":
            provider["apiKey"] = resolve_doubao_oauth_api_key(
                account_id=str(provider.get("authAccountId") or "").strip() or None
            )
        if provider_type == ALPHA_MATTING_PROVIDER_TYPE:
            validate_alpha_matting_provider_config(provider_name, provider)
        provider["features"] = build_provider_feature_matrix(provider)

        if require_api_key and auth_mode == "api_key" and not provider["apiKey"] and not (
            stored_account and stored_account.kind == "api_key"
        ):
            raise ValueError(
                f"Provider '{provider_name}' requires a non-empty apiKey."
            )

        return provider

    def _validate_doubao_reasoning_effort_fields(self, provider):
        if "reasoningEffort" not in provider:
            return
        effort = require_doubao_reasoning_effort(provider.get("reasoningEffort"))
        if effort:
            provider["reasoningEffort"] = effort

    def _validate_grok_reasoning_effort_fields(self, provider):
        if "reasoningSummary" in provider:
            raise ValueError("Grok providers do not support reasoningSummary.")
        if "reasoningEffort" not in provider:
            return
        effort = require_grok_reasoning_effort(provider.get("reasoningEffort"))
        if effort:
            provider["reasoningEffort"] = effort

    def _load_provider_document(self):
        provider_config_path = self._resolve_provider_config_path()
        with open(provider_config_path, "r", encoding="utf-8") as f:
            payload = json.load(f)

        if not isinstance(payload, dict):
            raise ValueError("modelProvider.json must contain a top-level object.")

        providers = payload.get("providers")
        if providers is None:
            providers = {}
        if not isinstance(providers, dict):
            raise ValueError("modelProvider.json 'providers' must be an object.")

        provider_ids = provider_ids_in_display_order(payload, providers)
        return provider_config_path, payload, {provider_id: providers[provider_id] for provider_id in provider_ids}

    def _should_include_official_providers(self, provider_config_path: str) -> bool:
        explicit_path = str(os.environ.get(self.CONFIG_PATH_ENV) or "").strip()
        if not explicit_path:
            return True
        config_dir = os.path.dirname(os.path.abspath(provider_config_path))
        workspace_root = os.path.abspath(get_workspace_root())
        return config_dir == workspace_root or config_dir == os.path.join(workspace_root, "config")

    def _merge_official_providers(self, provider_config_path: str, providers: dict) -> dict:
        if not self._should_include_official_providers(provider_config_path):
            return providers
        official = build_official_providers(existing_providers=providers)
        if not official:
            return providers
        return {**official, **providers}

    def _load_config(self):
        provider_config_path, _, providers = self._load_provider_document()
        providers = self._merge_official_providers(provider_config_path, providers)
        providers = resolve_provider_credential_references(
            providers,
            store_path=api_key_store_path(get_workspace_root()),
        )

        normalized = copy.deepcopy(self._load_workspace_config(provider_config_path))
        normalized["providers"] = {
            str(provider_name): self._validate_provider_config(
                str(provider_name),
                provider_payload,
                require_api_key=False,
            )
            for provider_name, provider_payload in providers.items()
        }
        return normalized

    def get_config(self):
        return self._load_config()

    def get_workspace_config(self):
        """Return config/config.json without loading or resolving any Provider credentials."""
        provider_config_path = self._resolve_provider_config_path()
        return copy.deepcopy(self._load_workspace_config(provider_config_path))

    def get_provider_config(self, provider_name):
        provider_id = str(provider_name or "").strip()
        if not provider_id:
            raise ValueError("provider_name is required")

        provider_config_path, _, providers = self._load_provider_document()
        if provider_id in providers:
            selected_payload = providers[provider_id]
        else:
            spec = get_official_provider_spec(provider_id)
            selected_payload = (
                build_official_provider_config(spec, existing_providers=providers)
                if spec is not None and self._should_include_official_providers(provider_config_path)
                else None
            )
            if selected_payload is None:
                raise ProviderNotFoundError(provider_id)

        resolved_providers = resolve_provider_credential_references(
            {provider_id: selected_payload},
            store_path=api_key_store_path(get_workspace_root()),
        )

        return self._validate_provider_config(
            provider_id,
            resolved_providers[provider_id],
            require_api_key=True,
        )

    def get_provider_catalog(self, *, include_discovery_binding=False):
        """Return validated Provider metadata without resolving local credentials."""
        from src.provider_models import account_discovery_binding
        from src.providers.voice_registry import provider_voice_catalog
        from src.voice_settings import gateway_voice_candidate
        provider_config_path, _, providers = self._load_provider_document()
        providers = self._merge_official_providers(provider_config_path, providers)
        catalog = {}
        for raw_provider_name, provider_payload in providers.items():
            provider_name = str(raw_provider_name)
            declares_model_allowlist = (
                isinstance(provider_payload, dict)
                and ("models" in provider_payload or isinstance(provider_payload.get("model"), list))
            )
            provider = self._validate_provider_config(
                provider_name,
                provider_payload,
                require_api_key=False,
            )
            catalog_entry = {
                "model": str(provider.get("model") or ""),
                "supportmode": list(provider["supportmode"]),
                "type": str(provider.get("type") or ""),
                "authMode": str(provider.get("authMode") or ""),
                "authProvider": str(provider.get("authProvider") or ""),
                "responsesApi": provider.get("responsesApi") is True,
                "private": provider.get("private") is True,
                "features": copy.deepcopy(provider.get("features") or {}),
                "voice": provider_voice_catalog(provider),
            }
            if str(provider.get("description") or "").strip():
                catalog_entry["description"] = str(provider.get("description") or "").strip()
            if str(provider.get("label") or "").strip():
                catalog_entry["label"] = str(provider.get("label") or "").strip()
            if provider.get("official") is True:
                catalog_entry["official"] = True
            if gateway_voice_candidate(provider):
                catalog_entry["gateway_voice_candidate"] = True
            if declares_model_allowlist:
                catalog_entry["models"] = provider_model_ids(provider)
            if include_discovery_binding:
                catalog_entry["discovery_binding"] = account_discovery_binding(provider)
            catalog[provider_name] = catalog_entry
        return catalog

    def get_all_providers(self):
        return self.get_config().get("providers", {})
