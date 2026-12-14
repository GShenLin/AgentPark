from __future__ import annotations

import asyncio
import re
import sqlite3
from typing import Annotated, Literal, TypeVar
from urllib.parse import quote

from fastapi import HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import Field, ValidationError

from src.peer_network.device_chat_contracts import FILE_CHUNK, MAX_FILES, MAX_SAFE_BYTES, ChatGroupSettings, ChatId, ChatManifest, ChatModel, ChatProfile, ChatSend, ChatTargets, ChatText, MessageId
from src.peer_network.principal import PeerPrincipal
from src.providers.doubao_speech_auth import resolve_doubao_x_api_key

from .request_access import is_workspace_board_owner


class ChatRead(ChatModel):
    through: int = Field(ge=1, le=2**53 - 1)


class ChatTranslationRequest(ChatModel):
    text: ChatText
    target_language: Literal["zh", "en"]


class ChatTranslation(ChatModel):
    translation: str = Field(min_length=1)


def translate_chat_text(payload: ChatTranslationRequest) -> ChatTranslation:
    from src.providers.doubao_agent import DouBaoAgent

    config_error = "请在模型供应商设置中为 seed_audio（豆包）配置已开通机器翻译的 X-Api-Key。"
    try:
        provider = DouBaoAgent(provider_id="seed_audio", internal_memory_enabled=False)
    except ValueError as exc:
        raise HTTPException(503, config_error) from exc
    if provider.config.get("type") != "doubao" or not resolve_doubao_x_api_key(provider.config):
        raise HTTPException(503, config_error)
    try:
        result = provider.translate_text(
            [{"role": "user", "content": payload.text}],
            translation_target_language=payload.target_language,
        )
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(502, f"豆包机器翻译失败：{exc}") from exc
    return ChatTranslation(translation=result["response"])


MAX_METADATA_BODY = 100_000
BodyContract = TypeVar("BodyContract", bound=ChatModel)


async def read_body(request: Request, content_type: str, limit: int) -> bytearray:
    if request.headers.get("content-type", "").partition(";")[0].strip().lower() != content_type:
        raise HTTPException(415, f"This device chat request requires {content_type}.")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > limit:
            raise HTTPException(413, "Device chat request exceeds the chunk or metadata limit.")
        body.extend(chunk)
    return body


async def read_metadata(request: Request, contract: type[BodyContract]) -> BodyContract:
    body = await read_body(request, "application/json", MAX_METADATA_BODY)
    try:
        return await asyncio.to_thread(contract.model_validate_json, body)
    except ValidationError as exc:
        raise HTTPException(422, exc.errors(include_input=False, include_context=False, include_url=False)) from exc


def register_device_chat_routes(app, peer_api) -> None:
    prefix = "/api/device-chat"

    def require_chat_access(request: Request) -> None:
        if not is_workspace_board_owner(request):
            peer_api.require_local(request)

    def chat(request: Request, response: Response):
        require_chat_access(request)
        response.headers["Cache-Control"] = "no-store"
        return peer_api.service.chat

    @app.get(prefix + "/directory")
    async def directory(request: Request, response: Response):
        im = chat(request, response)
        avatars = await asyncio.to_thread(im.store.metadata.avatars)
        return {"me": im.store.me, "ready": im.scope is not None, "devices": list(im.devices.values()), "avatars": avatars,
                "read_receipts_unavailable": [peer for peer in im.devices if im.legacy(peer)]}

    @app.get(prefix + "/profile")
    async def get_profile(request: Request, response: Response) -> ChatProfile:
        peer_api.core.access_api.require_registered_user(request)
        response.headers["Cache-Control"] = "no-store"
        store = peer_api.service.chat.store
        return ChatProfile(avatar=await asyncio.to_thread(store.metadata.avatar, store.me))

    @app.put(prefix + "/profile")
    async def set_profile(request: Request, response: Response):
        im = chat(request, response)
        profile = await read_metadata(request, ChatProfile)
        await asyncio.to_thread(im.store.metadata.set_avatar, im.store.me, profile.avatar)
        return profile

    @app.post(prefix + "/rooms")
    async def open_room(request: Request, response: Response):
        im = chat(request, response)
        targets = await read_metadata(request, ChatTargets)
        try:
            room = await im.open_room(targets)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"id": room.id}

    @app.patch(prefix + "/rooms/{room_id}")
    async def update_group(request: Request, response: Response, room_id: ChatId):
        im = chat(request, response)
        settings = await read_metadata(request, ChatGroupSettings)
        try:
            room = await im.update_group(room_id, settings)
        except KeyError as exc:
            raise HTTPException(404, exc.args[0]) from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"room": im.store.room_view(room, settings.name)}

    @app.get(prefix + "/rooms")
    async def rooms(request: Request, response: Response, before: ChatId | None = None, unread_rooms: bool = False):
        im = chat(request, response)
        return await asyncio.to_thread(im.store.rooms, before, unread_rooms)

    @app.get(prefix + "/unread")
    async def unread(request: Request, response: Response, unread_rooms: bool = False):
        im = chat(request, response)
        return await asyncio.to_thread(im.store.activity, unread_rooms)

    @app.post(prefix + "/translate")
    async def translate(request: Request, response: Response) -> ChatTranslation:
        require_chat_access(request)
        response.headers["Cache-Control"] = "no-store"
        payload = await read_metadata(request, ChatTranslationRequest)
        return await asyncio.to_thread(translate_chat_text, payload)

    @app.get(prefix + "/rooms/{room_id}")
    async def history(request: Request, response: Response, room_id: ChatId,
                      before: Annotated[int | None, Query(ge=1, le=2**53 - 1)] = None):
        im = chat(request, response)
        try:
            result = await asyncio.to_thread(im.store.history, room_id, before)
        except KeyError as exc:
            raise HTTPException(404, exc.args[0]) from exc
        if before is None and result["room"]["scope"] == im.scope:
            im.request_profiles(result["room"]["members"])
        return result

    @app.delete(prefix + "/rooms/{room_id}")
    async def delete_room(request: Request, response: Response, room_id: ChatId):
        im = chat(request, response)
        try:
            await asyncio.to_thread(im.store.delete_room, room_id)
        except KeyError as exc:
            raise HTTPException(404, exc.args[0]) from exc
        return {"id": room_id}

    @app.post(prefix + "/rooms/{room_id}/messages")
    async def send(request: Request, response: Response, room_id: ChatId):
        im = chat(request, response)
        return await enqueue(im, room_id, await read_metadata(request, ChatSend))

    @app.put(prefix + "/rooms/{room_id}/transfers/{identifier}")
    async def offer_upload(request: Request, response: Response, room_id: ChatId, identifier: MessageId):
        im = chat(request, response)
        manifest = await read_metadata(request, ChatManifest)
        return {"offsets": await transfer_action(im.store.upload, room_id, identifier, manifest)}

    @app.post(prefix + "/rooms/{room_id}/messages/{identifier}/recall")
    async def recall_message(request: Request, response: Response, room_id: ChatId, identifier: MessageId):
        im = chat(request, response)
        await transfer_action(im.store.recalls.request, room_id, identifier)
        im.changed.set()
        return {"id": identifier}

    @app.put(prefix + "/rooms/{room_id}/transfers/{identifier}/{position}/{offset}")
    async def upload_chunk(request: Request, response: Response, room_id: ChatId, identifier: MessageId,
                           position: int, offset: int):
        im = chat(request, response)
        if not 0 <= position < MAX_FILES or not 0 <= offset <= MAX_SAFE_BYTES:
            raise HTTPException(422, "Invalid attachment position or offset.")
        data = await read_body(request, "application/octet-stream", FILE_CHUNK)
        return {"offsets": await transfer_action(im.store.upload_chunk, room_id, identifier, position, offset, bytes(data))}

    @app.delete(prefix + "/rooms/{room_id}/transfers/{identifier}")
    async def cancel_transfer(request: Request, response: Response, room_id: ChatId, identifier: MessageId):
        im = chat(request, response)
        await transfer_action(im.store.cancel, room_id, identifier)
        im.changed.set()
        return {"id": identifier}

    async def transfer_action(operation, *args, **kwargs):
        try:
            return await asyncio.to_thread(operation, *args, **kwargs)
        except KeyError as exc:
            raise HTTPException(404, exc.args[0]) from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        except sqlite3.OperationalError as exc:
            if getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL:
                raise HTTPException(507, "Not enough disk space to save this attachment.") from exc
            raise

    @app.get(prefix + "/rooms/{room_id}/attachments/{seq}/{position}")
    async def attachment(request: Request, room_id: ChatId, seq: int, position: int, preview: bool = False):
        require_chat_access(request)
        im = peer_api.service.chat
        if not 1 <= seq <= 2**53 - 1 or not 0 <= position < MAX_FILES:
            raise HTTPException(404, "Device chat attachment not found.")
        try:
            key, file, preview_type = await asyncio.to_thread(im.store.attachment, room_id, seq, position)
        except KeyError as exc:
            raise HTTPException(404, exc.args[0]) from exc
        if preview and not preview_type:
            raise HTTPException(415, "This attachment is available as a download only.")
        disposition = "inline" if preview else "attachment"
        requested_range = request.headers.get("range")
        through_board = isinstance(getattr(request.state, "peer_principal", None), PeerPrincipal)
        if file.size == 0 and through_board and requested_range == f"bytes=0-{FILE_CHUNK - 1}":
            requested_range = None  # Initial bounded cloud read of an empty attachment.
        status, start, end = attachment_range(requested_range, file.size)
        if through_board and end - start > FILE_CHUNK:
            raise HTTPException(413, "Cloud Board attachment requests must use bounded byte ranges.")

        async def stream():
            for offset in range(start - start % FILE_CHUNK, end, FILE_CHUNK):
                data = await asyncio.to_thread(im.store.attachment_chunk, key, position, offset)
                yield data[max(0, start - offset):end - offset]

        headers = {
            "Content-Disposition": f"{disposition}; filename*=UTF-8''{quote(file.name, safe='')}",
            "Cache-Control": "no-store",
            "Cross-Origin-Resource-Policy": "same-origin",
            "X-Content-Type-Options": "nosniff",
            "Accept-Ranges": "bytes",
            "Content-Length": str(end - start),
        }
        if status == 206:
            headers["Content-Range"] = f"bytes {start}-{end - 1}/{file.size}"
        return StreamingResponse(stream(), status_code=status, headers=headers,
                                 media_type=preview_type if preview else "application/octet-stream")

    async def enqueue(im, room_id: str, payload: ChatSend):
        await transfer_action(im.store.send, room_id, payload)
        im.changed.set()
        return {"id": payload.id}

    @app.put(prefix + "/rooms/{room_id}/read")
    async def mark_read(request: Request, response: Response, room_id: ChatId, payload: ChatRead):
        im = chat(request, response)
        await asyncio.to_thread(im.store.mark_read, room_id, payload.through)
        im.changed.set()
        return {"through": payload.through}


def attachment_range(value: str | None, size: int) -> tuple[int, int, int]:
    if value is None:
        return 200, 0, size
    match = re.fullmatch(r"bytes=(\d{1,16})-(\d{0,16})", value)
    if match:
        start = int(match[1])
        end = min(size, int(match[2]) + 1) if match[2] else size
        if 0 <= start < end:
            return 206, start, end
    raise HTTPException(416, "Invalid attachment byte range.", headers={"Content-Range": f"bytes */{size}"})
