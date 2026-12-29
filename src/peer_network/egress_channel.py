"""A bounded, ordered byte stream over one authenticated WebRTC data channel."""
import asyncio

from .egress_contract import CHUNK_BYTES, WINDOW_CHUNKS


class EgressChannel:
    def __init__(self, channel, *, max_text_length: int = 253):
        self.channel = channel
        self.max_text_length = max_text_length
        self.opened = asyncio.Event()
        self.closed = asyncio.Event()
        self.credit = asyncio.Semaphore(WINDOW_CHUNKS)
        self.inflight = 0
        self.input = asyncio.Queue(maxsize=WINDOW_CHUNKS + 2)
        self.received_eof = False
        channel.on("open", self.opened.set)
        channel.on("close", self.closed.set)
        channel.on("message", self._receive)
        if channel.readyState == "open":
            self.opened.set()

    @property
    def is_open(self) -> bool:
        return self.channel.readyState == "open"

    def close(self) -> None:
        self.channel.close()
        self.closed.set()

    def _receive(self, frame) -> None:
        if frame == "ack":
            if self.inflight == 0:
                self.close()
            else:
                self.inflight -= 1
                self.credit.release()
            return
        if isinstance(frame, bytes):
            if not 0 < len(frame) <= CHUNK_BYTES or self.received_eof:
                self.close()
                return
        elif not isinstance(frame, str) or not 0 < len(frame) <= self.max_text_length:
            self.close()
            return
        if frame == "eof":
            if self.received_eof:
                self.close()
                return
            self.received_eof = True
        try:
            self.input.put_nowait(frame)
        except asyncio.QueueFull:
            self.close()

    def control(self, frame: str) -> None:
        if not self.is_open:
            raise ConnectionError("Peer egress channel closed.")
        self.channel.send(frame)

    async def wait_open(self) -> None:
        await self._while_connected(self.opened.wait())

    async def read(self) -> str | bytes:
        if not self.input.empty():
            return self.input.get_nowait()
        return await self._while_connected(self.input.get())

    async def _while_connected(self, operation):
        pending = asyncio.create_task(operation)
        stopped = asyncio.create_task(self.closed.wait())
        try:
            await asyncio.wait((pending, stopped), return_when=asyncio.FIRST_COMPLETED)
            if pending.done():
                return pending.result()
            raise ConnectionError("Peer egress channel closed.")
        finally:
            for task in (pending, stopped):
                task.cancel()
            await asyncio.gather(pending, stopped, return_exceptions=True)

    async def _upload(self, reader) -> None:
        while chunk := await reader.read(CHUNK_BYTES):
            await self.send_bytes(chunk)
        self.control("eof")

    async def send_bytes(self, data: bytes) -> None:
        for offset in range(0, len(data), CHUNK_BYTES):
            await self.credit.acquire()
            if not self.is_open:
                raise ConnectionError("Peer egress channel closed.")
            self.inflight += 1
            self.channel.send(data[offset:offset + CHUNK_BYTES])

    async def _download(self, writer) -> None:
        while True:
            frame = await self.read()
            if frame == "eof":
                # An HTTPS proxy has an outer TLS stream with no TCP half-close.
                # Keep reading the destination's inner TLS response in that case.
                if writer.can_write_eof():
                    writer.write_eof()
                await writer.drain()
                return
            if not isinstance(frame, bytes):
                raise ConnectionError("Invalid peer egress data frame.")
            writer.write(frame)
            await writer.drain()
            self.control("ack")

    async def bridge(self, reader, writer) -> None:
        async def transfer():
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(self._upload(reader))
                tasks.create_task(self._download(writer))

        try:
            await self._while_connected(transfer())
        finally:
            writer.close()
            try:
                async with asyncio.timeout(1):
                    await writer.wait_closed()
            except (OSError, TimeoutError):
                writer.transport.abort()
