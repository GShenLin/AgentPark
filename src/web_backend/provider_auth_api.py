from collections.abc import Callable

from fastapi import HTTPException, Path, Request
from pydantic import BaseModel, ConfigDict, Field

from src import workspace_settings
from src.provider_auth.codex_oauth import CodexOAuthError, authorization_status, login_manager
from src.provider_auth.codex_credential_sync import (
    import_local_codex_account,
    sync_local_codex_credentials,
)
from src.provider_auth.codex_quota import CodexQuotaError, read_codex_quota
from src.provider_auth.local_cli_sync import (
    LocalCliSyncError,
    apply_local_cli_account,
    import_local_cli_account,
    provider_id_for_local_target,
    start_local_cli_login,
    sync_local_cli_credentials,
)
from src.provider_auth.native_local_accounts import (
    LocalCliAccountStatus,
    list_local_accounts,
    read_local_account,
    read_local_codex_quota,
)
from src.provider_auth.store import AuthStoreError
from src.provider_auth.workbuddy_cli_auth import TARGET_ID as WORKBUDDY_CLI_TARGET, start_workbuddy_cli_login
from src.provider_auth.service import (
    ProviderAuthorizationError,
    activate_account,
    add_api_key_account,
    add_custom_endpoint,
    delete_account,
    delete_custom_endpoint,
    provider_status,
    start_login,
    submit_login_code,
    update_custom_endpoint,
    update_model_settings,
)
from src.web_backend.catalog_events import publish_model_list_changed
from src.provider_api_key_store import (
    ApiKeyAliasValidationError,
    add_api_key_alias,
    api_key_store_path,
    list_api_key_names,
)

from .domain_base import DomainBase
from .request_access import is_local_desktop_request
from src.harness.antigravity_account import AccountStatus, native_account
from src.harness.antigravity_usage import AntigravityUsageError, AntigravityUsageResult, read_antigravity_usage


class CodexCredentialSyncRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    accountId: str | None = Field(default=None, pattern=r"^[a-f0-9]{12}$")


def _native_status(request: Request, action: Callable[[], None] | None = None) -> AccountStatus:
    if not is_local_desktop_request(request):
        raise HTTPException(403, 'Open AgentPark locally to manage native accounts.')
    try:
        if action is not None:
            action()
        return native_account.status()
    except NotImplementedError as exc:
        raise HTTPException(501, str(exc)) from exc
    except (OSError, RuntimeError) as exc:
        raise HTTPException(409, str(exc)) from exc


class ProviderAuthApiDomain(DomainBase):
    def antigravity_account_status(self, request: Request) -> AccountStatus:
        return _native_status(request)

    def antigravity_account_login(self, request: Request) -> AccountStatus:
        return _native_status(request, native_account.start_login)

    def antigravity_account_sync(self, request: Request) -> AccountStatus:
        return _native_status(request, lambda: native_account.save_local(allow_new=False))

    def antigravity_account_import(self, request: Request) -> AccountStatus:
        return _native_status(request, lambda: native_account.save_local(allow_new=True))

    def antigravity_account_select(self, request: Request, account_id: str = Path(pattern='^[a-f0-9]{64}$')) -> AccountStatus:
        return _native_status(request, lambda: native_account.select(account_id))

    def antigravity_account_remove(self, request: Request, account_id: str = Path(pattern='^[a-f0-9]{64}$')) -> AccountStatus:
        return _native_status(request, lambda: native_account.remove(account_id))

    def antigravity_account_usage(self, request: Request) -> AntigravityUsageResult:
        if not is_local_desktop_request(request):
            raise HTTPException(403, 'Open AgentPark locally to inspect native account usage.')
        try:
            return read_antigravity_usage()
        except AntigravityUsageError as exc:
            raise HTTPException(502, str(exc)) from exc

    def list_local_native_accounts(self, request: Request) -> dict[str, list[LocalCliAccountStatus]]:
        if not is_local_desktop_request(request):
            raise HTTPException(403, 'Open AgentPark locally to inspect native accounts.')
        return {'accounts': list_local_accounts()}

    def get_local_native_account(self, request: Request, target_id: str = Path(pattern=r'^[a-z0-9_]+$')) -> LocalCliAccountStatus:
        if not is_local_desktop_request(request):
            raise HTTPException(403, 'Open AgentPark locally to inspect native accounts.')
        try:
            return read_local_account(target_id)
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc

    def get_local_codex_quota(self, request: Request) -> dict:
        if not is_local_desktop_request(request):
            raise HTTPException(403, 'Open AgentPark locally to inspect native account usage.')
        try:
            return read_local_codex_quota()
        except CodexQuotaError as exc:
            raise HTTPException(502, str(exc)) from exc

    def import_local_native_account(
        self,
        request: Request,
        target_id: str = Path(pattern=r'^[a-z0-9_]+$'),
    ) -> dict:
        if not is_local_desktop_request(request):
            raise HTTPException(403, 'Open AgentPark locally to import local CLI accounts.')
        try:
            provider_id = provider_id_for_local_target(target_id)
            result = import_local_cli_account(target_id)
            return {
                **result,
                "status": provider_status(provider_id),
                "localAccount": read_local_account(target_id),
            }
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except LocalCliSyncError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    def sync_local_native_account(
        self,
        request: Request,
        payload: CodexCredentialSyncRequest,
        target_id: str = Path(pattern=r'^[a-z0-9_]+$'),
    ) -> dict:
        if not is_local_desktop_request(request):
            raise HTTPException(403, 'Open AgentPark locally to sync local CLI credentials.')
        try:
            provider_id = provider_id_for_local_target(target_id)
            result = sync_local_cli_credentials(target_id, account_id=payload.accountId)
            return {
                **result,
                "status": provider_status(provider_id),
                "localAccount": read_local_account(target_id),
            }
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except LocalCliSyncError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    def apply_local_native_account(
        self,
        request: Request,
        payload: CodexCredentialSyncRequest,
        target_id: str = Path(pattern=r'^[a-z0-9_]+$'),
    ) -> dict:
        if not is_local_desktop_request(request):
            raise HTTPException(403, 'Open AgentPark locally to write local CLI credentials.')
        try:
            provider_id = provider_id_for_local_target(target_id)
            result = apply_local_cli_account(target_id, account_id=payload.accountId)
            return {
                **result,
                "status": provider_status(provider_id),
                "localAccount": read_local_account(target_id),
            }
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except LocalCliSyncError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    def start_local_native_account_login(
        self,
        request: Request,
        target_id: str = Path(pattern=r'^[a-z0-9_]+$'),
    ) -> dict:
        if not is_local_desktop_request(request):
            raise HTTPException(403, 'Open AgentPark locally to start local CLI login.')
        if target_id == WORKBUDDY_CLI_TARGET:
            try:
                return start_workbuddy_cli_login()
            except (OSError, RuntimeError, ValueError) as exc:
                raise HTTPException(409, str(exc)) from exc
        try:
            provider_id = provider_id_for_local_target(target_id)
            result = start_local_cli_login(target_id)
            return {
                **result,
                "status": provider_status(provider_id),
                "localAccount": read_local_account(target_id),
            }
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except LocalCliSyncError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    def import_codex_account(self) -> dict:
        try:
            result = import_local_codex_account()
            return {**result, "status": provider_status("openai")}
        except (CodexOAuthError, AuthStoreError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    def get_codex_quota(self, account_id: str = Path(pattern=r"^[a-f0-9]{12}$")) -> dict:
        try:
            result = read_codex_quota(account_id)
        except (CodexQuotaError, AuthStoreError) as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        if result is None:
            raise HTTPException(status_code=404, detail="未找到此 Codex OAuth 账号。")
        return result

    def sync_codex_credentials(self, payload: CodexCredentialSyncRequest) -> dict:
        try:
            result = sync_local_codex_credentials(account_id=payload.accountId)
            return {**result, "status": provider_status("openai")}
        except (CodexOAuthError, AuthStoreError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    def get_api_key_aliases(self) -> dict:
        path = api_key_store_path(workspace_settings.get_workspace_root())
        try:
            return {"names": list_api_key_names(path)}
        except (OSError, ValueError) as exc:
            raise HTTPException(status_code=500, detail=f"failed to read API key aliases: {exc}") from exc

    def add_api_key_alias(self, payload: dict) -> dict:
        path = api_key_store_path(workspace_settings.get_workspace_root())
        try:
            names = add_api_key_alias(
                path,
                name=payload.get("name"),
                api_key=payload.get("apiKey"),
            )
        except FileExistsError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ApiKeyAliasValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except (OSError, ValueError) as exc:
            raise HTTPException(status_code=500, detail=f"failed to save API key alias: {exc}") from exc
        return {"names": names, "selected": str(payload.get("name") or "")}

    def get_codex_status(self) -> dict:
        return authorization_status()

    def start_codex_login(self) -> dict:
        try:
            return login_manager.start()
        except CodexOAuthError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    def get_provider_status(self, provider_id: str) -> dict:
        try:
            return provider_status(provider_id)
        except (ProviderAuthorizationError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    def start_provider_login(self, provider_id: str) -> dict:
        try:
            return start_login(provider_id)
        except ProviderAuthorizationError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    def add_provider_api_key(self, provider_id: str, payload: dict) -> dict:
        try:
            activate = payload.get("activate")
            return add_api_key_account(
                provider_id,
                api_key=str(payload.get("apiKey") or ""),
                alias=str(payload.get("alias") or ""),
                identity=str(payload.get("identity") or ""),
                endpoint_id=str(payload.get("endpointId") or ""),
                activate=bool(activate) if isinstance(activate, bool) else False,
            )
        except ProviderAuthorizationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    def add_provider_custom_endpoint(self, provider_id: str, payload: dict) -> dict:
        try:
            return add_custom_endpoint(
                provider_id,
                base_url=str(payload.get("baseUrl") or ""),
                label=str(payload.get("label") or ""),
            )
        except ProviderAuthorizationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    def update_provider_custom_endpoint(self, provider_id: str, endpoint_id: str, payload: dict) -> dict:
        try:
            return update_custom_endpoint(
                provider_id,
                endpoint_id,
                base_url=str(payload.get("baseUrl") or ""),
                label=str(payload.get("label") or ""),
            )
        except ProviderAuthorizationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    def delete_provider_custom_endpoint(self, provider_id: str, endpoint_id: str) -> dict:
        try:
            return delete_custom_endpoint(provider_id, endpoint_id)
        except ProviderAuthorizationError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    def submit_provider_login_code(self, provider_id: str, payload: dict) -> dict:
        try:
            return submit_login_code(provider_id, str(payload.get("code") or ""))
        except ProviderAuthorizationError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    def activate_provider_account(self, provider_id: str, account_id: str) -> dict:
        try:
            return activate_account(provider_id, account_id)
        except ProviderAuthorizationError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    def update_provider_model_settings(self, provider_id: str, payload: dict) -> dict:
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="payload must be an object")
        url_override = payload["modelsUrlOverride"] if "modelsUrlOverride" in payload else None
        custom_models = payload["customModels"] if "customModels" in payload else None
        if url_override is not None and not isinstance(url_override, str):
            raise HTTPException(status_code=400, detail="modelsUrlOverride must be a string")
        try:
            status = update_model_settings(
                provider_id,
                models_url_override=url_override,
                custom_models=custom_models,
            )
        except ProviderAuthorizationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        official_id = str((status.get("modelSettings") or {}).get("officialProviderId") or "").strip() or None
        publish_model_list_changed(provider_id=official_id, reason="official_model_settings_updated")
        return status

    def delete_provider_account(self, provider_id: str, account_id: str) -> dict:
        try:
            return delete_account(provider_id, account_id)
        except ProviderAuthorizationError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc


__all__ = ["ProviderAuthApiDomain"]
