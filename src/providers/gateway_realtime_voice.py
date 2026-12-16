"""AgentPark gateway signaling. WebRTC media and tools remain on the calling device."""
import asyncio
import json
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from src.desktop_capture.contracts import CapturedFrame
from src.provider_auth_contracts import resolve_provider_request_credentials
from src.voice_settings import VOICE_MODEL, VoiceSettings, gateway_voice_candidate
from .curl_transport import CurlHttpTransport
from .curl_types import CurlResponse, CurlTransportError
from .openai_realtime_voice import OpenAIRealtimeVoiceProvider
from .voice_provider import VoiceCall, VoiceProvider
from .voice_screen import VoiceScreenSink


LOGGER = logging.getLogger(__name__)


class _Answer(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    protocol: Literal["openai-realtime-v4"]
    model: Literal[VOICE_MODEL]
    session_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    sdp: str = Field(pattern=r"^v=0", max_length=256_000)


class _ScreenItem(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    item_id: str = Field(pattern=r"^exec_[a-f0-9]{24}$")


def _result(response: CurlResponse, status: int) -> dict:
    # Neither an untrusted error body nor an echoed authorization header is UI text.
    if response.status_code != status:
        try:
            envelope = response.json()
        except ValueError:
            envelope = None
        error = envelope.get("error") if isinstance(envelope, dict) else None
        reason = error.get("reason") if isinstance(error, dict) else None
        detail = {
            401: "请检查网关密钥是否有效。",
            403: "该密钥没有实时语音权限。",
            404: "未找到语音路由或会话，请检查网关版本、模型发布和密钥绑定。",
            409: "网关语音会话状态已变化。",
            422: "请求格式与网关版本不匹配。",
            429: "上游语音服务请求过多，请稍后重新拨号。",
            502: "网关上游语音服务请求失败，请查看网关日志。",
            503: "语音路由或网关当前不可用。",
            504: "网关连接语音服务超时，请重新拨号。",
        }.get(response.status_code, "请检查网关配置和语音服务授权。")
        if reason == "realtime_upstream_auth":
            detail = "上游拒绝语音授权，请网关管理员检查官方账号及语音权限。"
        raise ValueError(f"网关语音请求失败（HTTP {response.status_code}）。{detail}")
    try:
        data = response.json()
    except ValueError:
        raise ValueError("网关未返回有效的语音协议 JSON。") from None
    if not isinstance(data, dict):
        raise ValueError("网关语音响应必须是 JSON 对象。")
    return data


def _published_voice(data: dict) -> dict | None:
    if data.get("object") != "list" or not isinstance(data.get("data"), list):
        raise ValueError("模型目录格式无效，请确认提供商的 Base URL 指向 AgentPark 网关。")
    matches = [entry for entry in data["data"] if isinstance(entry, dict) and entry.get("id") == VOICE_MODEL]
    if not any(entry.get("owned_by") == "agentpark" for entry in matches):
        return None
    if len(matches) != 1:
        raise ValueError("网关返回了重复的语音模型，请检查路由。")
    entry = matches[0]
    metadata = entry.get("metadata")
    if (entry.get("object") != "model" or not isinstance(metadata, dict)
            or metadata.get("protocols") != ["realtime_calls"]):
        raise ValueError("该模型没有声明 AgentPark 实时语音通话协议。")
    catalog = metadata.get("voice")
    # Only expose a catalog when the remote contract matches the local call implementation.
    expected = OpenAIRealtimeVoiceProvider.models[0]
    voice_ids = [voice.id for voice in expected.voices]
    if (not isinstance(catalog, dict) or catalog.get("id") != OpenAIRealtimeVoiceProvider.id
            or catalog.get("delegation") is not True or not isinstance(catalog.get("models"), list)
            or len(catalog["models"]) != 1 or not isinstance(catalog["models"][0], dict)):
        raise ValueError("网关未提供受支持的实时语音目录，请检查两端版本。")
    model = catalog["models"][0]
    voices = model.get("voices")
    if (model.get("id") != VOICE_MODEL or not isinstance(voices, list) or len(voices) != len(voice_ids)
            or not all(isinstance(item, dict) and isinstance(item.get("id"), str) for item in voices)
            or {item["id"] for item in voices} != set(voice_ids)):
        raise ValueError("语音模型或音色目录与本机不匹配，请检查两端版本。")
    return GatewayRealtimeVoiceProvider.catalog()


@dataclass(frozen=True)
class GatewayVoiceEndpoint:
    base_url: str
    authorization: str = field(repr=False)

    @classmethod
    def from_provider(cls, config: dict) -> "GatewayVoiceEndpoint":
        if config.get("type") != "openai" or config.get("authMode", "api_key") != "api_key":
            raise ValueError("网关语音需要使用 OpenAI 兼容的 API Key 提供商。")
        url = config.get("baseUrl")
        if not isinstance(url, str) or not url:
            raise ValueError("请先保存 AgentPark 网关的 Base URL。")
        parsed = urlsplit(url)
        if (parsed.scheme not in {"https", "http"} or not parsed.hostname or parsed.username is not None
                or parsed.query or parsed.fragment or parsed.password is not None):
            raise ValueError("网关地址须为不含凭据、查询参数或片段的 HTTP(S) 地址。")
        credentials = resolve_provider_request_credentials(config)
        authorization = credentials.headers.get("Authorization")
        if not authorization or not authorization.startswith("Bearer ") or not authorization[7:].strip():
            raise ValueError("请为此供应商配置有效的 AgentPark 网关密钥。")
        return cls(credentials.base_url.rstrip("/"), authorization)

    def request_options(self, path: str, timeout: int, payload: dict | None = None) -> dict:
        headers = {"Authorization": self.authorization, "Accept": "application/json"}
        if payload is not None:
            headers["Content-Type"] = "application/json"
        return {
            "url": self.base_url + path, "method": "GET" if payload is None else "POST",
            "headers": headers, "follow_redirects": False, "timeout_sec": timeout,
            "max_response_bytes": 2_000_000 if payload is None else 512_000,
            "body": None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        }

    async def discover(self) -> dict | None:
        try:
            response = await CurlHttpTransport().request_async(**self.request_options("/models", 12))
        except CurlTransportError as exc:
            raise ValueError(f"无法连接网关模型目录（{type(exc).__name__}），请检查地址和网络。") from None
        return _published_voice(_result(response, 200))


class GatewayScreen(VoiceScreenSink):
    """The per-call handle never reaches the browser. Only requested frames cross the gateway."""
    def __init__(self, endpoint: GatewayVoiceEndpoint, handle: str):
        self._endpoint = endpoint
        self._handle = handle
        self._lock = threading.Lock()

    def publish(self, session_id: str, frame: CapturedFrame, current: Callable[[], bool]) -> str:
        with self._lock:
            endpoint, handle = self._endpoint, self._handle
        if not handle or not current():
            raise RuntimeError("通话已结束，截图未发送。")
        payload = {"session_id": handle, "frame": frame.model_dump()}
        try:
            response = CurlHttpTransport().request(**endpoint.request_options("/realtime/screen", 40, payload))
            return _ScreenItem.model_validate(_result(response, 200)).item_id
        except (CurlTransportError, ValidationError):
            raise RuntimeError("网关未确认接收截图，请检查连接和网关版本。") from None
        except ValueError as exc:
            raise RuntimeError(str(exc)) from None

    def close(self) -> None:
        with self._lock:
            if not self._handle:
                return
            handle, self._handle = self._handle, ""
            endpoint, self._endpoint = self._endpoint, None
        try:
            options = endpoint.request_options("/realtime/end", 4, {"session_id": handle})
            if _result(CurlHttpTransport().request(**options), 200).get("closed") is not True:
                raise ValueError("Missing gateway close acknowledgement.")
        except (CurlTransportError, ValueError) as exc:
            LOGGER.warning("Gateway screen close not confirmed (%s). Server lease will expire.", type(exc).__name__)


class GatewayRealtimeVoiceProvider(VoiceProvider):
    id = "agentpark-realtime"
    label = "AgentPark 网关实时语音"
    protocol = OpenAIRealtimeVoiceProvider.protocol
    delegation = True
    models = OpenAIRealtimeVoiceProvider.models

    @classmethod
    def accepts(cls, config: dict) -> bool:
        return gateway_voice_candidate(config)

    async def create_call(self, config: dict, sdp: str | None, context: str, settings: VoiceSettings,
                          *, ice_servers: tuple[dict, ...] = ()) -> VoiceCall:
        if not self.accepts(config):
            raise ValueError("网关语音需要已保存的 OpenAI 兼容地址和网关密钥。")
        self.validate(settings)
        if not sdp or not sdp.startswith("v=0") or "m=audio" not in sdp:
            raise ValueError("网关语音需要麦克风 WebRTC offer。")
        endpoint = await asyncio.to_thread(GatewayVoiceEndpoint.from_provider, config)
        # Do not send context to a stale endpoint or a revoked route.
        if await endpoint.discover() is None:
            raise ValueError(f"当前密钥未发现 {VOICE_MODEL}。请在网关发布实时语音，并核对密钥绑定的供应商。")
        payload = {"model": settings.model, "voice": settings.voice, "sdp": sdp, "context": context}
        try:
            options = endpoint.request_options("/realtime/calls", 55, payload)
            response = await CurlHttpTransport().request_async(**options)
            answer = _Answer.model_validate(_result(response, 201))
        except CurlTransportError as exc:
            raise ValueError(f"网关语音连接失败（{type(exc).__name__}），请重新拨号。") from None
        except ValidationError:
            raise ValueError("网关未返回有效的语音通话连接信息。") from None
        if "m=audio" not in answer.sdp:
            raise ValueError("网关未返回 WebRTC 音频通道。")
        return VoiceCall(sdp=answer.sdp, model=answer.model, protocol=answer.protocol,
                         screen=GatewayScreen(endpoint, answer.session_id))
