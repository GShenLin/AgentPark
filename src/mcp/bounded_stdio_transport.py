"""Bounded stdio MCP client transport using streaming oversized-reply draining."""
from __future__ import annotations

from contextlib import asynccontextmanager
import logging
import sys
from typing import Any, TextIO

import anyio
import anyio.lowlevel

from src.mcp.oversized_reply import (
    BoundedAsyncLineReader,
    OversizedReplyUnrecoverableError,
    resolve_max_mcp_line_bytes,
    resolve_max_recoverable_bytes,
)

logger = logging.getLogger(__name__)


@asynccontextmanager
async def bounded_stdio_client(
    server: Any,
    *,
    max_line_bytes: int | None = None,
    max_recoverable_bytes: int | None = None,
    errlog: TextIO = sys.stderr,
    on_unrecoverable: Any = None,
):
    """Stdio MCP client transport with bounded stdout reading and oversized-reply draining."""
    import mcp.types as mcp_types
    from mcp.client.stdio import (
        PROCESS_TERMINATION_TIMEOUT,
        _create_platform_compatible_process,
        _get_executable_command,
        _terminate_process_tree,
        get_default_environment,
    )
    from mcp.shared.message import SessionMessage

    line_limit = resolve_max_mcp_line_bytes() if max_line_bytes is None else int(max_line_bytes)
    drain_limit = (
        resolve_max_recoverable_bytes()
        if max_recoverable_bytes is None
        else int(max_recoverable_bytes)
    )
    read_stream_writer, read_stream = anyio.create_memory_object_stream(0)
    write_stream, write_stream_reader = anyio.create_memory_object_stream(0)
    unrecoverable_error = False

    try:
        command = _get_executable_command(server.command)
        env = (
            {**get_default_environment(), **server.env}
            if server.env is not None
            else get_default_environment()
        )
        process = await _create_platform_compatible_process(
            command=command,
            args=server.args,
            env=env,
            errlog=errlog,
            cwd=server.cwd,
        )
    except OSError:
        await read_stream.aclose()
        await write_stream.aclose()
        await read_stream_writer.aclose()
        await write_stream_reader.aclose()
        raise

    async def stdout_reader() -> None:
        nonlocal unrecoverable_error
        assert process.stdout, "Opened process is missing stdout"
        reader = BoundedAsyncLineReader(
            process.stdout,
            max_line_bytes=line_limit,
            max_recoverable_bytes=drain_limit,
        )
        try:
            async with read_stream_writer:
                while True:
                    try:
                        raw_line, _oversized = await reader.read_line()
                    except OversizedReplyUnrecoverableError as exc:
                        unrecoverable_error = True
                        if callable(on_unrecoverable):
                            on_unrecoverable(exc)
                        logger.warning(
                            "Closing MCP stdio transport after unrecoverable oversized reply: %s",
                            exc,
                        )
                        try:
                            await process.stdout.aclose()
                        except Exception:
                            pass
                        return
                    if not raw_line:
                        return
                    line_text = raw_line.decode(
                        encoding=server.encoding,
                        errors=server.encoding_error_handler,
                    ).strip()
                    if not line_text:
                        continue
                    try:
                        message = mcp_types.JSONRPCMessage.model_validate_json(line_text)
                    except Exception as exc:
                        logger.exception("Failed to parse JSONRPC message from server")
                        await read_stream_writer.send(exc)
                        continue
                    await read_stream_writer.send(SessionMessage(message))
        except anyio.ClosedResourceError:
            await anyio.lowlevel.checkpoint()

    async def stdin_writer() -> None:
        assert process.stdin, "Opened process is missing stdin"
        try:
            async with write_stream_reader:
                async for session_message in write_stream_reader:
                    payload = session_message.message.model_dump_json(
                        by_alias=True,
                        exclude_none=True,
                    )
                    await process.stdin.send(
                        (payload + "\n").encode(
                            encoding=server.encoding,
                            errors=server.encoding_error_handler,
                        )
                    )
        except anyio.ClosedResourceError:
            await anyio.lowlevel.checkpoint()

    async with anyio.create_task_group() as tg, process:
        tg.start_soon(stdout_reader)
        tg.start_soon(stdin_writer)
        try:
            yield read_stream, write_stream
        finally:
            if process.stdin:
                try:
                    await process.stdin.aclose()
                except Exception:
                    pass
            wait_timeout = 0.25 if unrecoverable_error else PROCESS_TERMINATION_TIMEOUT
            try:
                with anyio.fail_after(wait_timeout):
                    await process.wait()
            except TimeoutError:
                await _terminate_process_tree(process)
            except ProcessLookupError:
                pass
            await read_stream.aclose()
            await write_stream.aclose()
            await read_stream_writer.aclose()
            await write_stream_reader.aclose()


__all__ = ["bounded_stdio_client"]
