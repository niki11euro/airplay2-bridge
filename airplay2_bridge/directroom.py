"""One independent AirPlay clock per direct player. No MA audio source."""
import asyncio
import contextlib
import logging
import time
from collections import deque

from aiosendspin.models.types import GoodbyeReason
from aiosendspin.server import AudioFormat, ClientDisconnectedEvent
from blockclock import raw_ns
from bridge import Room
from directclock import DirectClock

LOG = logging.getLogger("bridge.direct")
PCM = AudioFormat(sample_rate=48000, bit_depth=16, channels=2)
RESERVE = 320


class Counters:
    def __init__(self):
        self.begin()

    def begin(self):
        self.sent = self.drops = self.gaps = 0
        self.last = None

    def summary(self):
        return f"Sendspin commits {self.sent}, expired {self.drops}, gaps {self.gaps}"

    def boundary(self):
        self.last = None

    def close(self):
        self.boundary()


class DirectRoom(Room):
    """Reuse the receiver, volume parser and audition leases, never VBAN."""
    def __init__(self, key, cfg, home, adv, manager):
        super().__init__(key, dict(cfg, latency_ms=0), home, adv,
                         blockaudio=True, alternate=Counters())
        self.manager = manager
        self.peer = manager.peers[key]
        self.chunks = deque()
        self.timeline = DirectClock(-RESERVE, 0)
        self.epoch = self.completed_epoch = 0
        self.stream = None
        self._stream_group = None
        self.role = self.peer.roles_by_family("player")[0]
        self._client_id = self.peer.client_id
        self.issue = ""
        self.last_feed = self.last_commit = 0.
        self.last_lead = None
        self.lowest_lead = None
        self.last_pts = None
        self._lost = False

    def configure(self, flags):
        self.rx.guard.enabled = flags["buffer_correction"]
        self.rx.guard.diagnostics = flags["buffer_diagnostics"]
        self.rx.on_block = self.block
        self.rx.advance_ms = 0
        self.rx.listen_reserve = self.listen_reserve = RESERVE

    def handoff(self):
        return f"Sendspin, last lead {self.last_lead} ms"

    def update_guard(self):
        self.rx.playing = bool(self.wanted and self.stream and self.peer.is_connected and not self._lost
                               and not self.closing and not self.yielded)

    def state_change(self, state, attrs):
        # MA can disappear when the Echo selects this server. It is not the clock.
        self.renderer_state, self.renderer_attrs = state, attrs
        self._renderer_grouped = any(x != self.entity for x in attrs.get("group_members") or ())
        if self.key == "radio":
            value = attrs.get("volume_level")
            if type(value) in (float, int) and 0 <= value <= 1:
                self._level(round(value * 100))

    def _level(self, value):
        if type(value) is not int or not 0 <= value <= 100:
            return
        old = self.level
        self.level = self.rx.volume = value
        if self.wanted and value != old and self.pending is None and time.monotonic()-self.received_at > .8:
            self.sync()

    def _volume(self):
        if self.key == "echo" and not self._lost and self.peer.is_connected:
            self._level(self.role.get_player_volume())

    async def _apply_volume(self):
        if self.pending is None:
            return
        if not self.wanted or self.yielded or time.monotonic() - self.received_at > 3:
            self.pending = None
            return
        if self._renderer_grouped or not self.peer.is_connected or not self.stream:
            return
        if self.key == "radio" and not self.manager.radio.stats()["stream_owned"]:
            return
        level, self.pending = self.pending, None
        if not 0 <= level <= 100 or self.level == level:
            return
        if self.key == "echo":
            self.role.set_player_volume(level)
        else:
            await self.home.call(self.entity, "volume_set", volume_level=level/100)

    def event(self, kind, value):
        if self._lost and kind == "volume":
            return
        if kind == "start" and not self.wanted:
            self._volume()
            self.issue = ""
            self.last_pts = self.lowest_lead = self.last_lead = None
            self.last_feed = self.last_commit = 0.
            self.epoch += 1
            self.chunks.clear()
        super().event(kind, value)
        if kind == "stop":
            self.pending = None

    def _invalidate(self):
        self.chunks.clear()
        self.epoch += 1
        self.last_pts = None
        self.output.boundary()
        self.changed.set()

    def flush(self, *, lost=False):
        self.generation += 1
        self._reset_listen()
        self.set_probe(0)
        self.receiving = False
        self.last_feed = self.last_commit = 0.
        self.mute_until = 0.
        self.timeline.reset()
        self.rx.guard.reset()
        self._invalidate()

    def block(self, record):
        if not self.wanted or self.closing or self.yielded or self._lost:
            return
        if self.rx.latency_reset or self.rx.latency_ignored:
            self.issue = "AirPlay hat die Zeitvorgabe verworfen."
            self.yielded = True
            self.flush()
            return
        if record.discontinuity or record.flush or record.stop:
            self.flush(lost=record.discontinuity)
        if not record.pcm:
            return
        now = time.monotonic()
        if record.play_ns is not None:
            self.receiving = True
            self.last_feed = now
        before = self.timeline.breaks
        raw = raw_ns()
        server = self.manager.server.clock.now_us()
        chunks = self.timeline.feed(record, raw, server, self._live_delta(now))
        if self.timeline.breaks != before:
            self.generation += 1
            self._invalidate()
        if chunks:
            if len(self.chunks) + len(chunks) > 80:
                self.output.gaps += 1
                self.flush(lost=True)
                return
            self.chunks.extend(chunks)
            self.changed.set()

    def owned(self):
        if self._lost or not self.stream or not self.peer.is_connected or not self.wanted or self.yielded:
            return False
        return self.key == "echo" or self.manager.radio.stats()["stream_owned"]

    def can_measure(self):
        return bool(self.owned() and not self.closing and self.rx.streaming
                    and self.timeline.stats()["clock_ready"]
                    and time.monotonic()-self.last_feed < .25
                    and time.monotonic()-self.last_commit < .25)

    def snapshot(self):
        self._volume()
        s = super().snapshot()
        if time.monotonic() - self.last_feed > .25:
            s.update(clock_ready=False, locked=False)
        s.update(latency_ms=0, online=self.peer.is_connected and not self._lost, adaptive=True,
                 native_direct=True, route_ready=self.owned(), route_changed=self.yielded,
                 direct_error=self.issue, sent=self.output.sent, queue=len(self.chunks),
                 lead_at_send_ms=self.last_lead, min_lead_ms=self.lowest_lead,
                 max_late_ms=0, last_pts_us=self.last_pts)
        return s

    async def _end(self):
        if self.stream is not None:
            group, stream = self._stream_group, self.stream
            self._stream_group = None
            self.stream = None
            self.update_guard()
            # The SDK may already have moved the client to a different group.
            if group is None or group.clients != [self.peer] or stream.is_stopped:
                return
            with contextlib.suppress(Exception):
                async with asyncio.timeout(3):
                    await group.stop()

    def _echo_lost(self, reason=None):
        self._lost = True
        self.pending = None
        if not self.yielded:
            if reason not in (None, GoodbyeReason.RESTART, GoodbyeReason.SHUTDOWN):
                self.yielded = True
                self.issue = "Echo freigegeben. Bei Bedarf erneut in AirPlay wählen."
            else:
                self.issue = "Warte auf die Sendspin-Verbindung zum Echo."
        self.flush()
        self.update_guard()

    def _server_event(self, server, event):
        # A disconnect and reattach may both happen between two control ticks.
        if isinstance(event, ClientDisconnectedEvent) and event.client_id == self._client_id:
            self._echo_lost(event.goodbye_reason)

    def _resume_echo(self):
        # Passive only. The SDK may have replaced both client and player role.
        peer = self.manager.server.get_client(self._client_id)
        if (not peer or peer.client_id != self._client_id or not peer.is_connected
                or not peer.is_paired or not peer.available or self._renderer_grouped
                or peer.group.clients != [peer] or peer.group.has_active_stream
                or peer.group is self.manager.peers["radio"].group):
            return
        roles = peer.roles_by_family("player")
        if not roles or peer.awaits_role_state("player"):
            return
        self.peer = self.manager.echo = self.manager.peers["echo"] = peer
        self.role = roles[0]
        self._lost = False
        if not self.yielded:
            self.issue = ""

    async def _tick(self):
        if self.completed_epoch != self.epoch:
            await self._end()
            self.completed_epoch = self.epoch
        if self.key == "echo":
            if self._lost:
                self._resume_echo()
                return
            if not self.peer.is_connected or not self.peer.available:
                self._echo_lost()
                await self._end()
                return
        if not self.peer.is_connected or not self.peer.available:
            if not self._lost:
                self._lost = True
                self.yielded = True
                self.issue = "Lokaler Sendspin-Player getrennt. Bitte die Verbindung prüfen."
                self.flush()
                await self._end()
            return
        if self._lost:
            self._lost = False
            self.role = self.peer.roles_by_family("player")[0]
            self.issue = ""
        self._volume()
        if not self.wanted or self.yielded or self.closing:
            await self._end()
            return
        if self._renderer_grouped:
            raise RuntimeError("grouped")
        if self.stream is None and self.chunks:
            group = self.peer.group
            # start_stream() would reclaim disconnected group members or
            # replace an existing stream. Neither is ours to take over.
            if group.clients != [self.peer] or group.has_active_stream:
                raise RuntimeError("Sendspin group unavailable")
            self.stream = group.start_stream()
            self._stream_group = group
            self.update_guard()
            async with asyncio.timeout(3):
                while self.peer.awaits_playback(self.role):
                    if self.epoch != self.completed_epoch or not self.wanted:
                        return
                    await asyncio.sleep(.005)
        await self._apply_volume()
        while self.stream and self.chunks and self.completed_epoch == self.epoch and self.wanted:
            pts, pcm = self.chunks.popleft()
            lead = pts - self.manager.server.clock.now_us()
            minimum = self.role.get_output_delay_us() + max(50_000, self.role.get_min_buffer_us())
            if lead < minimum:
                self.output.drops += 1
                if self.last_pts is not None:
                    self.output.gaps += 1
                    self._invalidate()
                    return
                if self.output.drops > 80 and not self.output.sent:
                    raise RuntimeError("insufficient lead")
                continue
            if self.last_pts is not None and pts != self.last_pts + 25000:
                raise RuntimeError("discontinuous")
            self.stream.prepare_audio(pcm, PCM)
            async with asyncio.timeout(2):
                start = await self.stream.commit_audio(play_start_us=pts)
            if start != pts:
                raise RuntimeError("retimed")
            if self.epoch != self.completed_epoch:
                return
            self.last_commit = self.output.last = time.monotonic()
            self.last_pts = pts
            self.last_lead = round(lead/1000, 2)
            self.lowest_lead = min(self.last_lead, self.lowest_lead or self.last_lead)
            self.output.sent += 1
            if self.output.sent == 1:
                LOG.info("Sendspin direkt %s first commit, lead %.1f ms", self.key, self.last_lead)

    async def control(self):
        unsubscribe = (self.manager.server.add_event_listener(self._server_event)
                       if self.key == "echo" else None)
        try:
            while not self.closing:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self.changed.wait(), .25)
                self.changed.clear()
                try:
                    await self._tick()
                except Exception as exc:
                    if self._lost and self.key == "echo":
                        await self._end()
                        continue
                    LOG.warning("Sendspin direkt %s interrupted (%s)", self.key, type(exc).__name__)
                    self.issue = "Sendspin-Ausgabe unterbrochen. Verbindung und Vorlauf prüfen."
                    self.yielded = True
                    self.pending = None
                    self.flush()
                    await self._end()
        finally:
            if unsubscribe:
                unsubscribe()
            await self._end()
