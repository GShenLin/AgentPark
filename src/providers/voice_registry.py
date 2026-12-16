"""Explicit supported voice vendors; no chat-API compatibility inference."""
from .openai_realtime_voice import OpenAIRealtimeVoiceProvider
from .doubao_voice import DoubaoVoiceProvider
from .volcengine_rtc_voice import VolcengineRtcVoiceProvider
from .voice_provider import VoiceProvider
from .gateway_realtime_voice import GatewayRealtimeVoiceProvider

LOCAL_CATALOGS: tuple[type[VoiceProvider], ...] = (
    OpenAIRealtimeVoiceProvider, DoubaoVoiceProvider, VolcengineRtcVoiceProvider,
)


def voice_provider(config: dict) -> VoiceProvider:
    for provider in (*LOCAL_CATALOGS, GatewayRealtimeVoiceProvider):
        if provider.accepts(config):
            return provider()
    raise ValueError("所选供应商尚无实时语音配置。请在智能体的语音设置中选择可用的供应商。")


def provider_voice_catalog(config: dict) -> dict | None:
    # Catalog generation is local. A compatible chat endpoint alone never advertises voice.
    for provider in LOCAL_CATALOGS:
        if provider.accepts(config):
            return provider.catalog()
    return None
