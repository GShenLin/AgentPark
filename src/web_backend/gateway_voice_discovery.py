"""Load voice options on demand for a saved provider, without changing its settings."""
import asyncio

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from src.config_loader import ConfigLoader, ProviderNotFoundError
from src.providers.gateway_realtime_voice import GatewayVoiceEndpoint


class DiscoveryRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    provider_id: str = Field(min_length=1)


async def discover_gateway_voice(payload: DiscoveryRequest):
    def saved_endpoint():
        loader = ConfigLoader()
        provider_id = payload.provider_id.strip()
        entry = loader.get_provider_catalog().get(provider_id)
        if entry is None:
            raise ProviderNotFoundError(provider_id)
        if entry.get("type") != "openai" or entry.get("authMode") != "api_key":
            raise ValueError("请选择已保存的 OpenAI 兼容 API Key 供应商。")
        return GatewayVoiceEndpoint.from_provider(loader.get_provider_config(provider_id))

    try:
        endpoint = await asyncio.to_thread(saved_endpoint)
        return {"catalog": await endpoint.discover()}
    except ProviderNotFoundError:
        raise HTTPException(404, "未找到已保存的模型提供商，请重新打开智能体配置。") from None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
