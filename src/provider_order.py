"""Validate the display order stored alongside the provider definitions."""


def provider_ids_in_display_order(payload: dict, providers: dict) -> list[str]:
    if "providerOrder" not in payload:
        return list(providers)
    explicit_order = payload["providerOrder"]
    if not isinstance(explicit_order, list) or any(
        not isinstance(provider_id, str) for provider_id in explicit_order
    ):
        raise ValueError("modelProvider.json 'providerOrder' must be an array of provider IDs.")
    seen: set[str] = set()
    for provider_id in explicit_order:
        if provider_id not in providers:
            raise ValueError(f"modelProvider.json 'providerOrder' references unknown provider {provider_id!r}.")
        if provider_id in seen:
            raise ValueError(f"modelProvider.json 'providerOrder' repeats provider {provider_id!r}.")
        seen.add(provider_id)
    return [*explicit_order, *(provider_id for provider_id in providers if provider_id not in seen)]
