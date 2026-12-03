"""A TCP proxy in front of Postgres that can simulate a failover (01-foundation §3.3).

``cut()`` resets every open connection (``SO_LINGER 0``, like a dead primary) and
refuses new ones until ``restore()``. The proxy runs its own asyncio loop in a
daemon thread, so blocking test code cannot stall it.
"""

from __future__ import annotations

import asyncio
import contextlib
import socket
import struct
import threading
from collections.abc import Iterator


class FlakyProxy:
    def __init__(self, upstream_host: str, upstream_port: int) -> None:
        self._up = (upstream_host, upstream_port)
        self._loop = asyncio.new_event_loop()
        self._server: asyncio.Server | None = None
        self._writers: set[asyncio.StreamWriter] = set()
        self._down = False
        self.connections_total = 0
        self.connections_refused = 0
        self.port = 0
        ready = threading.Event()
        self._thread = threading.Thread(target=self._run, args=(ready,), daemon=True)
        self._thread.start()
        if not ready.wait(10):
            raise RuntimeError("FlakyProxy did not start")

    @property
    def connections_open(self) -> int:
        # Two writers (client side, upstream side) per proxied connection.
        return len(self._writers) // 2

    def _run(self, ready: threading.Event) -> None:
        asyncio.set_event_loop(self._loop)
        self._server = self._loop.run_until_complete(
            asyncio.start_server(self._handle, "127.0.0.1", 0)
        )
        self.port = self._server.sockets[0].getsockname()[1]
        ready.set()
        self._loop.run_forever()

    @staticmethod
    def _reset(writer: asyncio.StreamWriter) -> None:
        sock = writer.get_extra_info("socket")
        if sock is not None:
            with contextlib.suppress(OSError):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        writer.transport.abort()

    async def _pipe(self, src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
        try:
            while data := await src.read(65536):
                dst.write(data)
                await dst.drain()
        except (ConnectionError, OSError):
            pass
        finally:
            dst.transport.abort() if self._down else dst.close()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self._down:
            self.connections_refused += 1
            self._reset(writer)
            return
        try:
            up_reader, up_writer = await asyncio.open_connection(*self._up)
        except OSError:
            self._reset(writer)
            return
        self.connections_total += 1
        self._writers |= {writer, up_writer}
        try:
            await asyncio.gather(self._pipe(reader, up_writer), self._pipe(up_reader, writer))
        finally:
            self._writers -= {writer, up_writer}

    def _call(self, fn: object) -> None:
        fut = asyncio.run_coroutine_threadsafe(self._async_call(fn), self._loop)
        fut.result(10)

    @staticmethod
    async def _async_call(fn: object) -> None:
        assert callable(fn)
        fn()

    def cut(self) -> None:
        """Reset every open connection and refuse new ones until ``restore()``."""

        def _cut() -> None:
            self._down = True
            for w in list(self._writers):
                self._reset(w)

        self._call(_cut)

    def restore(self) -> None:
        def _restore() -> None:
            self._down = False

        self._call(_restore)

    @contextlib.contextmanager
    def outage(self) -> Iterator[None]:
        self.cut()
        try:
            yield
        finally:
            self.restore()

    def close(self) -> None:
        def _close() -> None:
            self._down = True
            for w in list(self._writers):
                self._reset(w)
            if self._server is not None:
                self._server.close()

        self._call(_close)
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(10)
