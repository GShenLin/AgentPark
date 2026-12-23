from collections.abc import Iterable

from src.config_loader import ConfigLoader
from src.provider_models import provider_model_ids


PROVIDER_VISIBILITY_CONTEXT_KEY = "_include_private_providers"


def provider_options_include_private(context: object | None) -> bool:
    if not isinstance(context, dict) or PROVIDER_VISIBILITY_CONTEXT_KEY not in context:
        return True
    value = context.get(PROVIDER_VISIBILITY_CONTEXT_KEY)
    if not isinstance(value, bool):
        raise ValueError(f"{PROVIDER_VISIBILITY_CONTEXT_KEY} must be a boolean")
    return value


def _provider_is_visible(config: dict, include_private: bool) -> bool:
    return include_private or config.get("private") is not True


def build_provider_options_for_support_modes(
    supported_modes: Iterable[str],
    providers: object | None = None,
    *,
    include_private: bool = True,
) -> list[dict]:
    if not isinstance(include_private, bool):
        raise TypeError("include_private must be a boolean")
    if providers is None:
        try:
            loader = ConfigLoader()
            catalog = getattr(loader, "get_provider_catalog", None)
            providers = catalog() if callable(catalog) else loader.get_all_providers()
        except Exception:
            providers = {}

    supported_mode_set = {str(item or "").strip() for item in supported_modes if str(item or "").strip()}
    options: list[dict] = []
    if not supported_mode_set or not isinstance(providers, dict):
        return options

    for provider_id, config in providers.items():
        if not isinstance(config, dict):
            continue
        if not _provider_is_visible(config, include_private):
            continue
        modes = config.get("supportmode")
        mode_set = {str(item or "").strip() for item in modes if str(item or "").strip()} if isinstance(modes, list) else set()
        if not mode_set.intersection(supported_mode_set):
            continue
        text = str(provider_id or "").strip()
        if text:
            label = str(config.get("label") or "").strip() or text
            options.append({"value": text, "label": label})

    return options


def build_provider_support_list(
    providers: object | None = None,
    *,
    include_private: bool = True,
) -> list[dict]:
    if not isinstance(include_private, bool):
        raise TypeError("include_private must be a boolean")
    if providers is None:
        try:
            loader = ConfigLoader()
            catalog = getattr(loader, "get_provider_catalog", None)
            providers = catalog() if callable(catalog) else loader.get_all_providers()
        except Exception:
            providers = {}

    items: list[dict] = []
    if not isinstance(providers, dict):
        return items

    for provider_id, config in providers.items():
        if isinstance(config, dict) and not _provider_is_visible(config, include_private):
            continue
        if not isinstance(provider_id, str):
            provider_id = str(provider_id)
        modes: list[str] = []
        features: dict = {}
        provider_type = ""
        description = ""
        if isinstance(config, dict):
            provider_type = str(config.get("type") or "").strip().lower()
            description = str(config.get("description") or "").strip()
            raw_modes = config.get("supportmode")
            if isinstance(raw_modes, (list, tuple, set)):
                for mode in raw_modes:
                    if mode is None:
                        continue
                    value = str(mode).strip()
                    if value:
                        modes.append(value)
            raw_features = config.get("features")
            if isinstance(raw_features, dict):
                features = dict(raw_features)
        item = {
            "id": provider_id,
            "type": provider_type,
            "description": description,
            "supportmode": modes,
            "features": features,
        }
        if isinstance(config, dict):
            label = str(config.get("label") or "").strip()
            if label:
                item["label"] = label
            if config.get("official") is True:
                item["official"] = True
            model_ids = provider_model_ids(config)
            if model_ids:
                item["model"] = model_ids[0]
            if "models" in config or isinstance(config.get("model"), list):
                item["models"] = model_ids
        items.append(item)

    return items
