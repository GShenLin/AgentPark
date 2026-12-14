from __future__ import annotations

import asyncio
from datetime import date
from typing import Any

from fastapi import HTTPException

from src.cli_provider_runtime.http_transport import UpstreamHttpError
from src.provider_auth.codex_oauth import CodexOAuthError
from src.public_gateway.service import PublicGatewayService
from src.public_gateway.store import GatewayRouteError
from src.public_gateway.usage_stats import BillingBreakdown, UsageBreakdown

from .device_gateway_billing import workspace_device_billing
from .billing_task_titles import read_billing_task_titles


class PublicGatewayApiDomain:
    def __init__(self, *, peer_service=None) -> None:
        self.service = PublicGatewayService(peer_service=peer_service)

    def get_settings(self) -> dict[str, Any]:
        return self.service.settings()

    def get_access(self) -> dict[str, Any]:
        return self._management_call(self.service.access)

    def get_usage(self, date_text: str, breakdown: UsageBreakdown = "gateway_key") -> dict[str, Any]:
        return self._management_call(self.service.usage, date_text, breakdown)

    async def get_billing(self, month: str | None = None, breakdown: BillingBreakdown = "device") -> dict[str, Any]:
        if breakdown != "account_device":
            return await asyncio.to_thread(self._management_call, self.service.billing, month, breakdown)
        peer = self.service.peer_service() if self.service.peer_service else None
        if peer is None:
            raise HTTPException(503, "The workspace device identity is unavailable.")
        try:
            return await workspace_device_billing(self.service.usage_store, peer, month)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    async def get_task_billing(self, day: date, breakdown: BillingBreakdown = "device") -> dict[str, Any]:
        day_text = day.isoformat()
        workspace_id = None
        unavailable = []
        if breakdown == "account_device":
            peer = self.service.peer_service() if self.service.peer_service else None
            if peer is None:
                raise HTTPException(503, "The workspace device identity is unavailable.")
            report = await workspace_device_billing(self.service.usage_store, peer, None, task_day=day)
            records = report["records"]
            unavailable = report["unavailableDevices"]
            workspace_id = peer.identity.peer_id
        else:
            records = await asyncio.to_thread(self._management_call, self.service.task_billing, day_text, breakdown)
        titles = await asyncio.to_thread(read_billing_task_titles, {row["taskId"] for row in records}, day_text,
                                         workspace_id=workspace_id)
        return {"date": day_text, "records": records, "taskTitles": titles, "unavailableDevices": unavailable}

    def update_settings(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._management_call(self.service.update_settings, payload)

    def replace_models(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._management_call(self.service.replace_models, payload)

    def create_key(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._management_call(self.service.create_key, payload)

    def update_key(self, key_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._management_call(self.service.update_key, key_id, payload)

    def delete_key(self, key_id: str) -> dict[str, Any]:
        return self._management_call(self.service.delete_key, key_id)

    def test(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._management_call(self.service.test, payload)

    @staticmethod
    def _management_call(function, *args):
        try:
            return function(*args)
        except UpstreamHttpError as exc:
            detail = exc.body.decode("utf-8", errors="replace")
            if exc.status == 401:
                detail += "\n上游账号认证失败，请在模型供应商中检查绑定账号和 API Key；OAuth 账号请重新登录后重试。"
            raise HTTPException(status_code=502, detail=f"Upstream HTTP {exc.status}: {detail}") from exc
        except CodexOAuthError as exc:
            raise HTTPException(
                status_code=502,
                detail=f"上游 OpenAI OAuth 授权不可用，请在模型供应商中重新登录对应账号后重试。\n{exc}",
            ) from exc
        except GatewayRouteError as exc:
            raise HTTPException(status_code=404 if exc.status == 404 else 400, detail=str(exc)) from exc
        except KeyError as exc:
            message = str(exc.args[0]) if exc.args else str(exc)
            raise HTTPException(status_code=404, detail=message) from exc
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc


__all__ = ["PublicGatewayApiDomain"]
