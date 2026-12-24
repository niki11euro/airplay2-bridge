"""Publish Shairport's own AirPlay 2 and RAOP metadata on the LAN only."""
import asyncio
import logging
from ipaddress import IPv4Address

from zeroconf import IPVersion, NonUniqueNameException
from zeroconf.asyncio import AsyncServiceInfo, AsyncZeroconf

_LOG = logging.getLogger(__name__)
_TYPES = {"_raop._tcp", "_airplay._tcp"}


class Advertiser:
    """One mDNS responder for all rooms, with ownership scoped to each listening port."""

    def __init__(self, ip: str, *, model_overrides=None):
        self.ip = IPv4Address(ip)
        self._models = dict(model_overrides or {})
        if self.ip.is_unspecified or self.ip.is_multicast or self.ip.is_reserved:
            raise ValueError("A local unicast IPv4 address is required")
        self.host = f"better-airplay-receiver-{self.ip.packed.hex()}.local."
        self._zc = None
        self._records = {}
        self._locks = {}
        self._tasks = set()
        self._closing = False

    async def start(self):
        if self._zc is None:
            self._zc = AsyncZeroconf(interfaces=[str(self.ip)], ip_version=IPVersion.V4Only)
            self._closing = False
        return self

    async def __aenter__(self):
        return await self.start()

    async def __aexit__(self, *exc):
        await self.close()

    def _schedule(self, fn, argument):
        if not self._closing:
            task = asyncio.create_task(fn(argument))
            self._tasks.add(task)
            task.add_done_callback(self._finished)

    def _finished(self, task):
        self._tasks.discard(task)
        if not task.cancelled() and (error := task.exception()):
            # Never include arbitrary receiver TXT values in logs.
            _LOG.error("AirPlay discovery operation failed (%s)", type(error).__name__)

    def announce(self, service):
        """Nonblocking receiver metadata callback."""
        self._schedule(self.publish, service)

    def remove(self, port: int):
        """Nonblocking receiver exit callback."""
        self._schedule(self.withdraw, port)

    def _info(self, service):
        field = service.__getitem__ if isinstance(service, dict) else lambda k: getattr(service, k)
        kind = field("service_type").removesuffix(".local.").rstrip(".")
        port = int(field("port"))
        if kind not in _TYPES or not 1 <= port <= 65535:
            raise ValueError("Invalid AirPlay service type or port")
        # A DNS instance label cannot contain literal dots or exceed 63 bytes.
        label = field("name").replace(".", "\u2024").encode("utf-8")[:63].decode("utf-8", "ignore")
        if not label or any(ord(char) < 32 for char in label):
            raise ValueError("Invalid AirPlay instance label")
        domain = kind + ".local."
        txt = field("txt")
        if port in self._models:
            # Only change the advertised model. Keep Shairport's identity,
            # capabilities and reported audio settings intact on each refresh.
            key = "model" if kind == "_airplay._tcp" else "am"
            txt = {**txt, key: self._models[port]}
        return AsyncServiceInfo(
            domain, label + "." + domain, port=port, properties=txt,
            addresses=[self.ip.packed], server=self.host,
        )

    async def publish(self, service):
        """Register or refresh an svrg record without blocking the audio pipe."""
        info = self._info(service)
        port = info.port
        async with self._locks.setdefault(port, asyncio.Lock()):
            if self._closing or self._zc is None:
                return
            key = (port, info.type)
            old = self._records.get(key)
            if old and old.name != info.name:
                await self._forget(key)
                old = None
            if old:
                if old.text == info.text:
                    return
                broadcast = await self._zc.async_update_service(info)
            else:
                # Probe for collisions. A previous incarnation's goodbye can linger for
                # a second. Retry once, never overwrite a namesake or invent a duplicate.
                try:
                    broadcast = await self._zc.async_register_service(info)
                except NonUniqueNameException:
                    await asyncio.sleep(1.25)
                    if self._closing:
                        return
                    broadcast = await self._zc.async_register_service(info)
            self._records[key] = info
            # Keep the lock until the last announcement, including on receiver exit.
            await broadcast
            if not old:
                _LOG.info("AirPlay discovery ready: %s on port %d", info.name, port)

    async def _forget(self, key):
        info = self._records.get(key)
        if info is not None:
            broadcast = await self._zc.async_unregister_service(info)
            self._records.pop(key, None)
            await broadcast

    async def withdraw(self, port: int):
        port = int(port)
        async with self._locks.setdefault(port, asyncio.Lock()):
            keys = [key for key in self._records if key[0] == port]
            await asyncio.gather(*(self._forget(key) for key in keys))

    async def close(self):
        self._closing = True
        if self._zc is not None:
            await asyncio.gather(*self._tasks, return_exceptions=True)
            try:
                # This dedicated responder owns only the two services per active room.
                # It sends their goodbyes together and removes its listeners.
                await self._zc.async_close()
            finally:
                self._records.clear()
                self._zc = None
