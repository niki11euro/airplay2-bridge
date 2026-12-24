"""Extra players use a session-scoped, host-only audio source for Music Assistant."""
from directnetwork import LOOPBACK
import asyncio
import secrets
import struct
import time
from urllib.parse import unquote

from aiohttp import web

# Unknown-length PCM WAV is understood by the Music Assistant ffmpeg input.
HEADER = struct.pack("<4sI4s4sIHHIIHH4sI", b"RIFF", 0xffffffff, b"WAVE", b"fmt ",
                     16, 1, 2, 48000, 48000 * 8, 8, 32, b"data", 0xffffffff)


class LocalOutput:
    def __init__(self, server):
        self.server = server
        self.listeners = set()
        self.uri = self.path = ""
        self.last = None
        self.sent = self.drops = self.gaps = 0

    def begin(self):
        self.close()
        self.path = "/airplay/" + secrets.token_hex(16) + ".wav"
        self.uri = f"http://{LOOPBACK}:{self.server.port}" + self.path
        self.server.outputs[self.path] = self
        self.sent = self.drops = self.gaps = 0

    def owns(self, content_id):
        # MA can wrap a live URL in a builtin://radio/... media URI.
        return bool(self.uri) and unquote(str(content_id)).removeprefix(
            "builtin://radio/").removeprefix("builtin://track/") == self.uri

    def send(self, data):
        if not data or not self.listeners:
            return
        now = time.monotonic()
        if self.last is not None and now - self.last >= .1:
            self.gaps += 1
        self.last = now
        for queue in self.listeners:
            if queue.full():
                queue.get_nowait()
                self.drops += 1
            queue.put_nowait(data)
        self.sent += 1

    def summary(self):
        return f"MA local stream blocks {self.sent}, skipped {self.drops}, gaps {self.gaps}"

    def boundary(self):
        self.last = None
        for queue in self.listeners:
            while not queue.empty():
                queue.get_nowait()

    def close(self):
        self.server.outputs.pop(self.path, None)
        self.boundary()
        for queue in self.listeners:
            queue.put_nowait(None)
        self.listeners.clear()


class LiveServer:
    def __init__(self):
        self.outputs = {}
        self.port = None

    async def stream(self, request):
        out = self.outputs.get(request.path)
        if request.remote != LOOPBACK or not out:
            raise web.HTTPNotFound()
        if len(out.listeners) >= 5:
            raise web.HTTPServiceUnavailable()
        if request.headers.get("Range", "bytes=0-") != "bytes=0-":
            raise web.HTTPRequestRangeNotSatisfiable()
        response = web.StreamResponse(headers={"Content-Type": "audio/wav",
            "Cache-Control": "no-store", "Accept-Ranges": "none",
            "icy-name": "AirPlay Bridge"})
        await response.prepare(request)
        if request.method == "HEAD":
            return response
        # Both probing and playback may open a connection. Never hold a
        # previous session open or allow a slow reader to block the others.
        if self.outputs.get(request.path) is not out:
            return response
        queue = asyncio.Queue(maxsize=24)
        out.listeners.add(queue)
        try:
            await response.write(HEADER)
            while True:
                try:
                    data = await asyncio.wait_for(queue.get(), 1)
                except TimeoutError:
                    if not request.transport or request.transport.is_closing():
                        break
                    continue
                if data is None:
                    break
                async with asyncio.timeout(1):
                    await response.write(data)
        except (ConnectionError, TimeoutError):
            pass
        finally:
            out.listeners.discard(queue)
        return response

    async def __aenter__(self):
        app = web.Application(client_max_size=1024)
        app.router.add_get("/airplay/{item}", self.stream)
        self.runner = web.AppRunner(app, access_log=None, shutdown_timeout=2)
        await self.runner.setup()
        try:
            await web.TCPSite(self.runner, LOOPBACK, 0).start()
            self.port = self.runner.addresses[0][1]
        except BaseException:
            await self.runner.cleanup()
            raise
        return self

    async def __aexit__(self, *exc):
        for out in list(self.outputs.values()):
            out.close()
        await self.runner.cleanup()
