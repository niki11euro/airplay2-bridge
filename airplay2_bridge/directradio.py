"""One temporary, playback-only Sendspin client for the verified DigitRadio."""
import asyncio
from contextlib import AsyncExitStack
from dataclasses import asdict
import json
from pathlib import Path
import re
from directnetwork import LOOPBACK
from urllib.parse import urlsplit

from aiosendspin.noise import Identity, InMemoryClientPairingStore

from experimental.companion import LIVE_BUFFER_MS, discover, renderer_id
from experimental.dlna_control import DlnaBusy, DlnaControl, _validate
from experimental.relay import CONTENT, Relay, Stats, player


class DirectRadio:
    """Approve client_id on the private server before calling start()."""

    def __init__(self, ip, delay_ms=0, codec="l16", *, renderer_entity=None):
        if not isinstance(ip, str) or _validate(f"http://{ip}/", loopback=True) != ip:
            raise ValueError("Invalid local address")
        if (type(delay_ms) is not int or not 0 <= delay_ms <= 3000
                or not isinstance(codec, str) or codec not in CONTENT):
            raise ValueError("Invalid radio output profile")
        if renderer_entity is None:
            renderer_entity = json.loads(Path("/data/options.json").read_text())["radio"]["entity"]
        self._udn = renderer_id(renderer_entity)
        self.ip, self.codec = ip, codec
        self.client = player(Identity.generate(), InMemoryClientPairingStore(),
                             delay_ms=delay_ms, live_buffer_ms=LIVE_BUFFER_MS)
        self.relay = None
        self._stats = Stats()
        self._stack = AsyncExitStack()
        self._lock = asyncio.Lock()
        self._closed = False

    @property
    def client_id(self):
        return self.client.identity.peer_id

    async def start(self, url):
        """Check model, UDN and availability before admitting any audio."""
        if (not isinstance(url, str)
                or not re.fullmatch(r"ws://" + re.escape(LOOPBACK) + r":[1-9][0-9]{0,4}/sendspin", url)
                or urlsplit(url).port is None):
            raise ValueError("Expected the local Sendspin server")
        async with self._lock:
            if self._closed or self.relay is not None:
                raise RuntimeError("Radio client already used")
            try:
                location = await discover(self.ip, self._udn)
                device = await self._stack.enter_async_context(DlnaControl(
                    location, expected_model="DigitRadio580", expected_udn=self._udn))
                if await device._state() not in ("STOPPED", "NO_MEDIA_PRESENT"):
                    raise DlnaBusy("Renderer is not idle")
                await self.client.set_unpaired_access(enabled=True)
                self.relay = await self._stack.enter_async_context(Relay(
                    self.client, device, self.ip, urlsplit(location).hostname,
                    codec=self.codec, observe=True))
                self._stats = self.relay.stats
                self._stack.push_async_callback(self._disconnect)
                async with asyncio.timeout(6):
                    await self.client.connect(url)
                    # The SDK returns before the server has registered the
                    # player. Relay would discard audio without a clock lock.
                    while not self.client.is_time_synchronized():
                        if not self.client.connected:
                            raise ConnectionError("Local Sendspin session ended")
                        await asyncio.sleep(.01)
            except BaseException:
                await self._release()
                raise

    def stats(self):
        """Local evidence of transfer only. Never return stream URLs or identity data."""
        out = self.relay and self.relay.current
        owned = bool(out and self.client.connected and not out.first and not out.ended.is_set()
                     and out.writer and not out.writer.is_closing()
                     and self.relay.device._ours == self.relay.url + out.path)
        return dict(asdict(self._stats), codec=self.codec, delay_ms=self.client.output_delay_ms,
                    live_buffer_ms=LIVE_BUFFER_MS, connected=self.client.connected,
                    synced=self.client.is_time_synchronized(), stream_owned=owned)

    async def _disconnect(self):
        # Disconnect first. This ends the current stream and lets its own
        # stop_if_ours() finish before Relay.__aexit__ cancels remaining jobs.
        await self.client.disconnect()
        jobs = tuple(self.relay.jobs)
        if jobs:
            await asyncio.wait(jobs, timeout=4)

    async def _release(self):
        self._closed = True
        try:
            await self._stack.aclose()
        finally:
            self.relay = None

    async def close(self):
        async with self._lock:
            await self._release()
