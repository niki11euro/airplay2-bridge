"""One Sendspin output for one idle DLNA renderer. Experimental, no HA writes.

Only the renderer can fetch its per-stream HTTP endpoint. Never reuse the
source URI after a stream boundary. No attempt to emulate the speaker clock.
"""
import asyncio
from contextlib import suppress
from dataclasses import dataclass
from ipaddress import IPv4Address
from . import RADIO_LABEL
from directnetwork import LOOPBACK
import logging
import secrets

from aiosendspin.client import SendspinClient
from aiosendspin.models.core import DeviceInfo
from aiosendspin.models.player import ClientHelloPlayerSupport, SupportedAudioFormat
from aiosendspin.models.types import AudioCodec, Roles

from .audio import LiveTap, Packetizer, TRIM_LIMIT_MS
from .dlna_control import DlnaError, _validate

LOG = logging.getLogger("radio_lab")
BYTES_PER_SECOND = 48_000 * 4
BUFFER_BYTES = 7 * BYTES_PER_SECOND
CONTENT = {"l16": "audio/L16;rate=48000;channels=2", "mp3": "audio/mpeg"}


def player(identity, store, *, delay_ms, cold_ms=1600, pairing=None, live_buffer_ms=250):
    """The actual downstream delay is positive and is applied ONCE by the SDK."""
    if not 0 <= delay_ms <= 5000 or not 0 <= cold_ms <= 5000:
        raise ValueError("Timing outside the supported range")
    return SendspinClient(
        identity, RADIO_LABEL, [Roles.PLAYER],
        device_info=DeviceInfo(product_name="AirPlay Bridge DLNA"),
        pairing_store=store, pairing_support=pairing,
        player_support=ClientHelloPlayerSupport(
            supported_formats=[SupportedAudioFormat(codec=AudioCodec.PCM, channels=2,
                                                      bit_depth=16, sample_rate=48000)],
            buffer_capacity=BUFFER_BYTES, supported_commands=[]),
        state_supported_commands=[], output_delay_ms=delay_ms,
        required_lead_time_ms=cold_ms, min_buffer_ms=live_buffer_ms,
    )


@dataclass
class Stats:
    received: int = 0
    sent: int = 0
    late: int = 0  # discarded after missing the delivery deadline
    recovered: int = 0  # delivered late, within a running stream’s reserve
    unsynced: int = 0
    overflow: int = 0
    clears: int = 0
    worst_dispatch_us: int = 0
    started: int = 0
    pos_reads: int = 0
    pos_changes: int = 0
    first_lead_ms: int | None = None
    send_ahead_ms: int | None = None
    get_ms: int | None = None
    first_send_us: int | None = None
    last_position_s: float | None = None
    errors: int = 0
    trim_changes: int = 0


class Output:
    """A session-scoped, connection-delimited HTTP audio stream."""

    def __init__(self, owner):
        self.owner = owner
        self.client = owner.client
        self.stats = owner.stats
        self.path = "/" + secrets.token_hex(24) + "." + owner.codec
        self.created = self.client.now_us()
        self.first = True
        self.stats.first_lead_ms = self.stats.get_ms = self.stats.first_send_us = None
        self.stats.last_position_s = None
        self.applied = owner.trim_ms
        self.queue = asyncio.Queue(maxsize=1024)
        self.queued = 0
        self.writer = None
        self.ended = asyncio.Event()
        self.connected = asyncio.Event()

    def close(self):
        self.ended.set()
        self.connected.set()  # unblock the cold-start timeout on stop
        if self.writer:
            self.writer.close()
            if self.queue.empty():
                self.queue.put_nowait((0, b""))

    def feed(self, ts, pcm):
        if self.ended.is_set():
            return
        if not self.client.is_time_synchronized():
            self.stats.unsynced += 1
            return
        if not pcm or len(pcm) % 4 or len(pcm) > BYTES_PER_SECOND:
            self.close()
            return
        if self.stats.first_lead_ms is None:
            self.stats.first_lead_ms = round((self.client.compute_play_time(ts) - self.created) / 1000)
        self.stats.received += 1
        # Retain raw PCM until close to delivery. Ahead-of-time Sendspin
        # buffering must not delay a user's adjustment by several seconds.
        if self.queue.full() or self.queued + len(pcm) > BUFFER_BYTES:
            self.stats.overflow += 1
            self.close()
            return
        self.queue.put_nowait((ts, pcm))
        self.queued += len(pcm)

    async def _wait(self, stamp, ahead=0):
        while self.client.is_time_synchronized() and not self.ended.is_set():
            wait_us = self.client.compute_play_time(stamp) - self.client.now_us()
            if wait_us <= ahead:
                return -wait_us
            await asyncio.sleep(min(.05, (wait_us - ahead) / 1e6))
        return None

    async def pump(self, writer):
        tap = pending = encoder = None
        # Encode MP3 ahead of its first packet deadline, including codec delay.
        # The actual send still follows each packet's compensated PTS.
        ahead = 160_000 if self.owner.codec == "mp3" else 3_000
        while not self.ended.is_set():
            if tap is None or tap.source == tap.end:
                if pending is None:
                    try:
                        pending = await asyncio.wait_for(self.queue.get(), 6.)
                    except TimeoutError:
                        return
                if self.ended.is_set():
                    return
                ts, pcm = pending
                pending = None
                self.queued -= len(pcm)
                if tap is None or not tap.append(ts, pcm):
                    # Stream boundary or clock jump. Never pull old history
                    # or encoder state into a new timestamp epoch.
                    tap = LiveTap(ts, self.owner.trim_ms)
                    tap.append(ts, pcm)
                    encoder = Packetizer(self.owner.codec)
                    self.applied = tap.applied
                    flowing = False
            if await self._wait(tap.time(tap.cursor), ahead) is None:
                return
            target = self.owner.trim_ms
            # Only pull actual *already queued* future samples. In a short
            # buffer keep the current tap and retry at the next quantum.
            while pending is None and tap.needs_more(target) and not self.queue.empty():
                ts, pcm = self.queue.get_nowait()
                if not tap.append(ts, pcm):
                    pending = (ts, pcm)
                    break
                self.queued -= len(pcm)
            stamp, raw = tap.render(target)
            if tap.applied != self.applied:
                self.stats.trim_changes += 1
                self.applied = tap.applied
            for pts, data in encoder.feed(stamp, raw):
                late = await self._wait(pts)
                if late is None:
                    return
                recovered = late > 25_000
                if recovered:
                    # An HTTP renderer has its own running sample clock. A
                    # dropped chunk permanently advances the rest of the track.
                    # Make up a short scheduler stall within half of the set
                    # lead (max 100 ms). Never replay a stale startup/backlog.
                    lead = self.client.output_delay_ms + self.applied
                    if not flowing or late > min(100_000, lead * 500):
                        self.stats.late += 1
                        flowing = False
                        continue
                if writer.is_closing():
                    return
                writer.write(data)
                async with asyncio.timeout(.25):
                    await writer.drain()
                if self.first:
                    self.stats.first_send_us = late
                    self.first = False
                flowing = True
                self.stats.recovered += int(recovered)
                self.stats.sent += 1
                self.stats.worst_dispatch_us = max(self.stats.worst_dispatch_us, late)

    async def observe(self):
        """Diagnostics only. A coarse AVTransport counter is not acoustic feedback."""
        previous = None
        while not self.ended.is_set():
            await asyncio.sleep(.5)
            try:
                value = await self.owner.device.position()
            except DlnaError:
                return
            if value is not None:
                self.stats.last_position_s = value
                self.stats.pos_reads += 1
                if previous is not None and value > previous:
                    self.stats.pos_changes += 1
                previous = value

    async def run(self):
        # Serialize even overlapping new starts behind cleanup of the prior URI.
        async with self.owner.transport:
            if self.ended.is_set():
                return
            probe = None
            try:
                await self.owner.device.start(self.owner.url + self.path)
                self.stats.started += 1
                if self.owner.observe:
                    probe = asyncio.create_task(self.observe())
                async with asyncio.timeout(10):
                    await self.connected.wait()
                await self.ended.wait()
            except (TimeoutError, DlnaError, OSError) as exc:
                self.stats.errors += 1
                LOG.warning("DLNA session stopped (%s)", type(exc).__name__)
            finally:
                self.close()
                if probe:
                    probe.cancel()
                    await asyncio.gather(probe, return_exceptions=True)
                try:
                    await self.owner.device.stop_if_ours()
                except DlnaError:
                    LOG.warning("No confirmed ownership at stop")


class Relay:
    """Start an opt-in listener on exactly one local address for a single peer."""

    def __init__(self, client, device, bind, peer, *, codec="l16", observe=False):
        if codec not in CONTENT:
            raise ValueError("Unknown format")
        for host in (bind, peer):
            _validate(f"http://{host}/", loopback=True)
            IPv4Address(host)
        if (bind == LOOPBACK) != (peer == LOOPBACK):
            raise ValueError("No crossing between loopback and LAN")
        self.bind, self.peer, self.codec = bind, peer, codec
        self.client, self.device, self.observe = client, device, observe
        self.stats = Stats()
        self.trim_ms = 0
        self.current = None
        self.playing = False
        self.transport = asyncio.Lock()
        self.jobs, self.connections = set(), set()

    def set_trim(self, delta_ms):
        """Select an absolute adjustment relative to the session's SDK delay."""
        if type(delta_ms) is not int or abs(delta_ms) > TRIM_LIMIT_MS:
            raise ValueError("Ungültiger Live-Vorlauf.")
        self.trim_ms = delta_ms

    @property
    def applied_trim_ms(self):
        if self.current is None or self.current.ended.is_set():
            return self.trim_ms
        return self.current.applied

    async def __aenter__(self):
        self.server = await asyncio.start_server(self._request, self.bind, 0,
                                                 limit=8192, backlog=5)
        self.url = f"http://{self.bind}:{self.server.sockets[0].getsockname()[1]}"
        c = self.client
        self.unregister = [
            c.add_stream_start_listener(self._start),
            c.add_stream_clear_listener(self._clear),
            c.add_audio_chunk_listener(self._audio),
            c.add_stream_end_listener(self._end),
            c.add_disconnect_listener(self._end),
        ]
        return self

    def _end(self, roles=None):
        if roles is None or 'player' in roles:
            self.playing = False
            if self.current:
                self.current.close()
                self.current = None

    def _start(self, message):
        if message.payload.player is not None:
            self._end()
            self.playing = True

    def _clear(self, message):
        roles = message.payload.roles
        if roles is None or "player" in roles:
            self.stats.clears += 1
            active = self.playing
            # Conservative lab policy: a partial clear also creates a fresh
            # URI. A gap is preferable to feeding old bytes on the new clock.
            self._end()
            self.playing = active

    def _audio(self, timestamp_us, pcm, fmt, send_ahead):
        if not self.playing:
            return
        # SDK wire lead in microseconds. Both saturated endpoints mean no sample.
        if type(send_ahead) is int and 0 < send_ahead < 0xFFFFFFFF:
            self.stats.send_ahead_ms = (send_ahead + 500) // 1000
        f = fmt.pcm_format
        if fmt.codec != AudioCodec.PCM or (f.channels, f.sample_rate, f.bit_depth) != (2, 48000, 16):
            self._end()
            return
        if not self.client.is_time_synchronized():
            self.stats.unsynced += 1
            return
        if self.current is None:
            if len(self.jobs) >= 2:
                self._end()
                return
            self.current = Output(self)
            task = asyncio.create_task(self.current.run())
            self.jobs.add(task)
            task.add_done_callback(self._done)
        try:
            self.current.feed(timestamp_us, pcm)
        except Exception as exc:
            self._end()
            LOG.warning("Packetizer stopped (%s)", type(exc).__name__)

    def _done(self, task):
        self.jobs.discard(task)
        if not task.cancelled() and task.exception() is not None:
            LOG.error("Output stopped (%s)", type(task.exception()).__name__)

    async def _request(self, reader, writer):
        task = asyncio.current_task()
        self.connections.add(task)
        session = None
        try:
            if writer.get_extra_info("peername")[0] != self.peer or len(self.connections)>5:
                return
            async with asyncio.timeout(2):
                req = await reader.readuntil(b"\r\n\r\n")
            first, *headers = req.decode("latin1").split("\r\n")
            method, path, proto = first.split(" ")
            out = self.current
            if (not out or path != out.path or out.ended.is_set() or
                    method not in ("GET","HEAD") or proto not in ("HTTP/1.1","HTTP/1.0")):
                writer.write(b"HTTP/1.0 404 Not Found\r\nConnection: close\r\n\r\n")
                return
            for line in headers:
                key, _, value = line.partition(":")
                if key.lower() == "range" and value.strip().lower() != "bytes=0-":
                    writer.write(b"HTTP/1.0 416 Range Not Satisfiable\r\n\r\n")
                    return
            if method == "GET":
                if out.writer is not None:
                    writer.write(b"HTTP/1.0 409 Conflict\r\n\r\n")
                    return
                session = out
                session.writer = writer
                self.stats.get_ms = round((self.client.now_us() - session.created) / 1000)
                session.connected.set()
            writer.write(("HTTP/1.0 200 OK\r\nContent-Type: "+CONTENT[self.codec]+
                          "\r\nConnection: close\r\nCache-Control: no-store\r\n"
                          "Accept-Ranges: none\r\ntransferMode.dlna.org: Streaming\r\n\r\n").encode())
            await writer.drain()
            if session:
                try:
                    await session.pump(writer)
                except (OSError, TimeoutError):
                    self.stats.errors += 1
                except Exception as exc:
                    self.stats.errors += 1
                    LOG.warning("Audio output stopped (%s)", type(exc).__name__)
        except (OSError, ValueError, TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            pass
        finally:
            if session:
                session.close()
            writer.close()
            self.connections.discard(task)
            with suppress(OSError, TimeoutError):
                await asyncio.wait_for(writer.wait_closed(), .5)

    async def __aexit__(self, *exc):
        for unsubscribe in self.unregister:
            unsubscribe()
        self._end()
        self.server.close()
        for task in tuple(self.connections):
            task.cancel()
        await asyncio.gather(*self.connections, return_exceptions=True)
        for task in tuple(self.jobs):
            task.cancel()
        await asyncio.gather(*self.jobs, return_exceptions=True)
        await self.server.wait_closed()
