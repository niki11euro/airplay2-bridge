"""AirPlay 2 Bridge with independent, configurable Music Assistant outputs."""
import asyncio
import contextlib
import json
import logging
import os
from pathlib import Path
import re
import secrets
import signal
import socket
import time

from advertise import Advertiser
from controls import Home, SENDSPIN_ENTITY
from directnetwork import ANY, LOOPBACK, lan_address, supervisor_network
from receiver import NQPTP, Receiver
from blockclock import BlockClock
from vban import Output
from panel import Store, Panel, Problem, PROBES, enabled_inputs
from timeline import Timeline, RESERVE_MS, AuditionDelay, RATE
from livestream import LiveServer, LocalOutput

LOG = logging.getLogger("bridge")
ENDPOINTS = {"echo": (7494, "EchoAirPlay", 6980), "radio": (7594, "DigiAirPlay", 6981)}
OFFLINE = {"unknown", "unavailable"}
# A timing discontinuity is not necessarily a change of source. Keep a
# continuous tap over short stalls. A full second exceeds the entire 820 ms
# history. Explicit flush/pause/source changes always clear it immediately.
HISTORY_TIMEOUT = 1.0
# Shairport 5.9, audio_blockaudio.c and rtp.c (AP2 Realtime): a typical
# two-second stream minus one second for pipe leaves <1 s for pre-roll.
# Keep 100 ms of headroom. The sender can offer less, so also monitor
# the process for an actual offset reset. Never rewrite a saved setting.
RESERVE_BOUND_MS = 900


def timing_reserves(offset_ms, adaptive):
    headroom = max(0, RESERVE_BOUND_MS + offset_ms)
    advance = min(RESERVE_MS, headroom) if adaptive else 0
    audition = min(320, (headroom - advance) // 10 * 10)
    return advance, audition


def settings():
    opts = json.loads(Path("/data/options.json").read_text())
    inputs = enabled_inputs(opts)
    for key in inputs:
        v = opts[key]
        if not (re.fullmatch(r"media_player\.[a-z0-9_]+", v["entity"])
                and re.fullmatch(r"vban_receiver--[a-zA-Z0-9_-]+", v["provider"])
                and re.fullmatch(r"[\w -]{1,35}", v["name"])
                and -1900 <= v["latency_ms"] <= 2000):
            raise ValueError(f"Check the app settings for {key}")
    if "echo" in inputs and any(opts["echo"][k] == opts["radio"][k] for k in ("entity", "provider", "name")):
        raise ValueError("The two receivers require different names, players and sources")
    virtual = opts.get("sendspin_entity") or SENDSPIN_ENTITY
    if virtual in {opts[key]["entity"] for key in inputs}:
        raise ValueError("The virtual output must be separate from both base players")
    return opts


class RadioTarget:
    """Second HA subscription. The virtual player owns transport, never hardware volume."""
    local = True

    def __init__(self, room):
        self.room = room
        self.state, self.attrs = "unavailable", {}
        self.grouped = False

    def state_change(self, state, attrs):
        previous = self.grouped
        self.state, self.attrs = state, attrs
        self.grouped = any(e != self.room.sendspin_entity for e in attrs.get("group_members") or ())
        if self.room.direct:
            self.room.playback_change(state, attrs)
            if self.grouped != previous:
                self.room.changed.set()


class Room:
    def __init__(self, key, cfg, home, adv, live=None, *, blockaudio=False, alternate=None):
        self.blockaudio = blockaudio
        self.home, self.adv = home, adv
        self.key = key
        self.entity = cfg["entity"]
        self.sendspin_entity = getattr(home, "sendspin_entity", SENDSPIN_ENTITY)
        self.name = cfg["name"]
        self.local = key not in ENDPOINTS
        if self.local:
            self.port = cfg["port"]
            self.output = LocalOutput(live)
            self.uri, self.labels = "", set()
        else:
            self.port, self.stream, udp = ENDPOINTS[key]
            self.uri = cfg["provider"] + "://audio_source/main"
            self.labels = {self.stream, f"VBAN Receiver [{self.stream}]", f"VBAN Receiver ({self.stream})"}
            self.output = alternate if alternate is not None else Output(
                self.stream, udp, getattr(getattr(home, "network", None), "host", LOOPBACK))
        self.rx = Receiver(self.name, self.port, cfg["latency_ms"], self.pcm, self.event)
        self.state, self.level, self.ours = "unavailable", None, False
        self.wanted = self.claimed = self.yielded = False
        self.changed = asyncio.Event()
        self.pending = self.sender = self.sent = None
        self.sent_at = self.received_at = self.started_at = 0.
        self.receiving = False
        # A receiver restart can reuse both the session number and store revision.
        self.instance = secrets.token_hex(16)
        self.session = 0
        self.stream_type = self._pending_stream_type = None
        self.offline_measure_until = 0.
        self.stop_before = 0.
        self.closing = False
        self.task = self.companion = None
        self.target = None
        self.switching = False
        self._volume_timer = None
        self.renderer_state, self.renderer_attrs = "unavailable", {}
        self._renderer_grouped = False
        self.first_packet_at = self.player_at = None
        self.mute_until = 0.
        self.measurement_owner = None
        self.generation = 0
        self._probe = bytearray()
        self._probe_until = 0.
        self._probe_timer = None
        self.listen_owner = self.audition = self._last_delivery = None
        self.listen_reserve = self.listen_ms = self._prime = 0
        self._listen_until = 0.
        self.timeline = Timeline(self.deliver, reserve_ms=0)
        self.rx.flush_callback = self.flush

    def bind_companion(self, companion):
        self.companion = companion
        if companion is not None and self.sendspin_entity not in self.home.rooms:
            self.target = RadioTarget(self)
            self.home.rooms[self.sendspin_entity] = self.target
            if current := self.home.states.get(self.sendspin_entity):
                self.target.state_change(current.get("s", "unavailable"), current.get("a", {}))

    @property
    def direct(self):
        return bool(self.companion and self.companion.direct)

    @property
    def play_entity(self):
        return self.sendspin_entity if self.direct else self.entity

    def refresh_route(self):
        """Only called with an idle AirPlay receiver. Don't carry claims between players."""
        self.claimed = self.ours = False
        self.stop_before = 0.
        self.pending = None
        if self.direct and self.target:
            self.playback_change(self.target.state, self.target.attrs)
        else:
            self.playback_change(self.renderer_state, self.renderer_attrs)
        self.changed.set()

    def direct_start_allowed(self):
        if not (self.target and self.companion.active and not self.target.grouped):
            return False
        if any(e != self.entity for e in self.renderer_attrs.get("group_members") or ()):
            return False
        if self.state not in ("idle", "off", "standby") and not self.ours:
            return False
        return (self.renderer_state in ("idle", "off", "standby") or
                (self.ours and self.companion.stream_owned))

    def configure(self, flags):
        self.rx.guard.enabled = flags["buffer_correction"]
        self.rx.guard.diagnostics = flags["buffer_diagnostics"]
        # Ask Shairport for the audio in advance. Pay the entire advance back
        # in PCM, so an unchanged setting has the same nominal presentation time.
        advance, reserve = timing_reserves(self.rx.offset_ms, flags["adaptive_timing"])
        if self.audition is None or reserve != self.listen_reserve:
            self.listen_reserve = self.rx.listen_reserve = reserve
            self.audition = AuditionDelay(reserve)
            self._reset_listen()
        if advance != self.rx.advance_ms:
            self.timeline.reset()
            self.rx.advance_ms = advance
            if self.blockaudio and advance:
                self.rx.on_block = self.block
                self.timeline = BlockClock(self.deliver, advance, self.rx.guard, self._invalid_clock)
            else:
                self.rx.on_block = None
                self.timeline = Timeline(self.deliver, reserve_ms=advance)

    def set_listen(self, delta_ms, *, owner=None):
        if (type(delta_ms) is not int or delta_ms % 10 or
                not -self.listen_reserve <= delta_ms <= 500 or
                not -1900 <= self.rx.offset_ms + delta_ms <= 2000 or
                (delta_ms and not owner)):
            raise ValueError("Invalid live offset")
        self.listen_ms = delta_ms
        self.listen_owner = owner
        self._listen_until = time.monotonic() + 20. if owner else 0.

    def _live_delta(self, now):
        if self._listen_until and now >= self._listen_until:
            self.set_listen(0)
        return self.listen_ms

    def _reset_listen(self):
        self.set_listen(0)
        self._last_delivery = None
        if self.audition is not None:
            self.audition.reset()
            self._prime = self.listen_reserve * (RATE // 1000)

    def can_measure(self):
        now = time.monotonic()
        if not (self.rx.streaming and self.receiving and self.wanted and not self._prime
                and not self.closing and not self.yielded and self.output.last is not None
                and 0 <= now-self.output.last < .25):
            return False
        if self.rx.on_block is not None and not self.timeline.stats()["clock_ready"]:
            return False
        if self.rx.playing:
            return True
        # A DLNA status timeout need not interrupt the actual audio. Only the
        # digital calibration gate may coast on a previously confirmed source.
        return self.state in OFFLINE and now < self.offline_measure_until

    def set_probe(self, delay_ms, *, owner=None, muted=False):
        """One short lease covers either the silent reference or the delayed probe."""
        if (type(delay_ms) is not int or (delay_ms != 0 and delay_ms not in PROBES)
                or (muted and (delay_ms or not owner))):
            raise ValueError("Invalid probe delay")
        if self._probe_timer is not None:
            self._probe_timer.cancel()
            self._probe_timer = None
        if self.measurement_owner is not None:
            self.mute_until = 0.
        self.measurement_owner = None
        self._probe = bytearray(delay_ms * 384)  # 48 frames/ms, stereo S32LE
        self._probe_until = 0.
        if delay_ms or muted:
            self.measurement_owner = owner
            self._probe_until = time.monotonic() + 10.
            if muted:
                self.mute_until = self._probe_until
            self._probe_timer = asyncio.get_running_loop().call_later(10., self.set_probe, 0)

    def _active_probe(self, now):
        # Also enforce the deadline if the event loop has not fired the timer yet.
        if self._probe_until and now >= self._probe_until:
            self.set_probe(0)
        return len(self._probe) // 384

    def snapshot(self):
        guard = self.rx.guard
        now = time.monotonic()
        probe_ms = self._active_probe(now)
        listen_ms = self._live_delta(now)
        grouped = self._renderer_grouped
        route_ready = self.state == "playing" and self.ours and self.rx.playing and not self.switching
        route_changed, route_stamp = False, None
        if self.direct:
            grouped = grouped or bool(self.target and self.target.grouped)
            route_ready = bool(route_ready and self.target and self.renderer_state not in OFFLINE
                               and self.companion.stream_owned)
            spin = self.companion.status()
            saved = spin["saved_ms"]
            route_changed = (not spin["synced"] or saved is None or spin["delay_ms"] != saved
                             or spin["applied_ms"] != saved or spin["codec"] != spin["saved_codec"])
            # Only stream boundaries, edits and discontinuities matter. Normal
            # traffic, position reports and mute windows must not change this stamp.
            counters = ("started", "clears", "errors", "late", "overflow", "unsynced", "trim_changes")
            route_stamp = ".".join(str(n) for n in (spin["seq"], *(spin["stats"][k] for k in counters)))
        return dict(blockaudio=self.rx.on_block is not None,
                    active=self.wanted, online=self.state not in OFFLINE, measurable=self.can_measure(),
                    grouped=grouped, route_changed=route_changed, route_stamp=route_stamp,
                    route_ready=route_ready, volume_pct=self.level,
                    requested_ms=self.rx.offset_ms-self.rx.advance_ms-self.listen_reserve,
                    advance_ms=self.rx.advance_ms,
                    latency_reset=self.rx.latency_reset, latency_ignored=self.rx.latency_ignored,
                    listen_reserve=self.listen_reserve, listen_ms=listen_ms, listening=self.listen_owner is not None,
                    ready=self.rx.healthy, instance=self.instance, session=self.session, muted=now < self.mute_until,
                    generation=self.generation, probe_ms=probe_ms, input_gaps=guard.gaps,
                    stream_type=self.stream_type, max_input_gap_ms=round(guard.max_gap * 1000, 1),
                    adaptive=bool(self.rx.advance_ms),trims=guard.trims,trimmed_ms=round(guard.trimmed/384,1),
                    gaps=self.output.gaps,drops=self.output.drops, **self.timeline.stats())

    def _invalid_clock(self):
        # A discontinuity must invalidate a running measurement. Short network
        # stalls are not explicit flushes and must preserve a live audition.
        self.generation += 1
        self.set_probe(0)
        if self.audition is not None:
            self.audition.reset()
            self._prime = self.listen_reserve * (RATE // 1000)
        self.output.boundary()
        self.offline_measure_until = 0.

    def block(self, record):
        if not self.wanted or self.yielded or self.closing:
            return
        if record.discontinuity or record.flush or record.stop:
            self.flush(lost=record.discontinuity)
        if record.pcm:
            if record.play_ns is not None:
                self.receiving = True
            self.timeline.feed(record)

    def flush(self, *, lost=False):
        self.generation += 1
        self._reset_listen()
        self.receiving = False
        self.set_probe(0)
        self.offline_measure_until = 0.
        if self.rx.on_block is not None:
            self.timeline.boundary(lost)
        else:
            self.timeline.reset()
        self.output.boundary()
        self.mute_until = 0.
        self.rx.guard.reset()

    def update_guard(self):
        playing = (self.wanted and self.ours and not self.yielded
                   and not self.closing and self.state == "playing")
        if self.rx.playing != playing:
            self.rx.guard.reset()
            self.rx.playing = playing
        if playing and self.player_at is None:
            self.player_at = time.monotonic()

    def handoff(self):
        # A player state acknowledgment is not the acoustic playback time.
        if self.first_packet_at is None or self.player_at is None:
            return "VBAN start or player confirmation missing"
        delta = (self.player_at - self.first_packet_at) * 1000
        return f"MA playing vs first {'local stream' if self.local else 'VBAN'} send {delta:+.0f} ms"

    def state_change(self, state, attrs):
        members = attrs.get("group_members")
        self._renderer_grouped = isinstance(members, (list, tuple)) and any(e != self.entity for e in members)
        if self.key == "radio":
            prior = self.renderer_state
            self.renderer_state, self.renderer_attrs = state, attrs
            if self.direct:
                # MA's virtual player intentionally advertises no volume commands.
                value = attrs.get("volume_level")
                if type(value) in (float, int) and 0 <= value <= 1:
                    old = self.level
                    self.rx.volume = self.level = round(100 * value)
                    if (self.ours and self.wanted and not self.yielded and self.level != old
                            and self.pending is None and time.monotonic() - self.received_at > .8):
                        self.sync()
                if prior != state:
                    self.changed.set()
                return
        self.playback_change(state, attrs)

    def playback_change(self, state, attrs):
        was, previous, old = self.state, self.level, self.ours
        if state not in OFFLINE:
            self.offline_measure_until = 0.
        elif was not in OFFLINE and self.rx.playing and self.can_measure() and not self.local:
            self.offline_measure_until = time.monotonic() + 75.
        self.state = state
        current = attrs.get("media_content_id") or ""
        self.ours = (current == self.uri or
                     (attrs.get("source") in self.labels and
                      (not current or current in self.labels or current.startswith(self.uri + "?"))))
        if self.local:
            self.ours = self.output.owns(current)
        elif self.direct and attrs.get("app_id") == self.uri and not current:
            self.ours = True
        if state not in OFFLINE and (not self.ours or state in ("idle", "paused", "off")):
            if self._probe_until:
                self.set_probe(0)
            if self.listen_owner is not None:
                self.set_listen(0)
        if not self.direct and isinstance(v := attrs.get("volume_level"), (float, int)) and 0 <= v <= 1:
            self.level = round(100 * v)
            self.rx.volume = self.level
        if state in OFFLINE:
            self.claimed = False
            self.pending = None
        elif self.ours and state in ("playing", "buffering", "paused"):
            self.claimed = True
            if (self.wanted and not self.yielded and self.level is not None
                    and (not old or previous != self.level)
                    and self.pending is None and time.monotonic() - self.received_at > .8):
                self.sync()
        elif self.wanted and self.claimed and not self.ours and state in ("playing", "paused", "off"):
            # Another source (including Spotify) took over. Never steal it back.
            if old or time.monotonic() - self.started_at > 6:
                self.yielded = True
                self.pending = None
                self.flush()
                if self.local:
                    self.output.close()
        self.update_guard()
        if (was, old) != (state, self.ours):
            if self.wanted or self.ours or was in OFFLINE or state in OFFLINE:
                LOG.info("%s player %s, live source %s", self.name, state, self.ours)
            self.changed.set()

    def sync(self):
        if self.level is not None and self.rx.active and self.rx.command("volume", self.level):
            self.sent_at, self.sent = time.monotonic(), self.level

    def pcm(self, data):
        if self.wanted and not self.yielded and not self.closing:
            if not self.receiving:
                self.receiving = True
                LOG.info("%s receiving PCM", self.name)
            self.timeline.feed(data)

    def deliver(self, data):
        if self.wanted and not self.yielded and not self.closing:
            before = self.output.drops
            now = time.monotonic()
            if self.audition is not None:
                if self._last_delivery is not None and now - self._last_delivery >= HISTORY_TIMEOUT:
                    self._reset_listen()
                self._last_delivery = now
                data = self.audition.feed(data, self._live_delta(now))
                # For timed blocks fill the MA input at real cadence during
                # the live reserve. Never pass an untimed startup burst.
                # Preserve the old initial silence removal for plain pipes.
                if self._prime:
                    count = min(self._prime, len(data))
                    self._prime -= count
                    if self.rx.on_block is None:
                        data = data[count:]
                        if not data:
                            return
            muted = now < self.mute_until
            if muted:
                data = bytes(len(data))
            if self._active_probe(now):
                # Keep the byte count and cadence of the original callback, even
                # across arbitrary block sizes. Never replay a muted input later.
                length = len(data)
                self._probe.extend(data)
                if not muted:
                    data = bytes(self._probe[:length])
                del self._probe[:length]
            self.output.send(data)
            if self.first_packet_at is None and self.output.last is not None:
                self.first_packet_at = self.output.last
            if self.output.drops != before:
                self.rx.guard.reset()

    def event(self, kind, value):
        if kind in ("start", "stop") and self._probe_until:
            self.set_probe(0)
        if kind in ("stop", "withdraw"):
            self.stream_type = self._pending_stream_type = None
        if kind == "stream_type":
            # Shairport can announce styp on either side of abeg. Keep an
            # early announcement separate from the previous session's stats.
            if self.closing or value not in ("Classic", "Realtime", "Buffered"):
                return
            if self.wanted:
                self.stream_type = value
            else:
                self._pending_stream_type = value
            LOG.info("AirPlay %s session %s stream_type=%s",
                     self.key, self.session if self.wanted else "pending", value)
        elif kind == "mdns":
            self.adv.announce(value)
        elif kind == "withdraw":
            self.adv.remove(self.port)
        elif kind == "start" and not self.wanted and not self.closing:
            self._reset_listen()
            self.session += 1
            self.stream_type, self._pending_stream_type = self._pending_stream_type, None
            if self.stream_type:
                LOG.info("AirPlay %s session %d stream_type=%s", self.key, self.session, self.stream_type)
            self.offline_measure_until = 0.
            self.stop_before = 0.
            self.wanted = True
            self.receiving = self.yielded = False
            self.claimed = self.ours and self.state in ("playing", "buffering")
            self.sent = self.sender = self.pending = None
            self.received_at = self.sent_at = 0.
            self.started_at = time.monotonic()
            self.first_packet_at = self.player_at = None
            self.timeline.reset()
            self.mute_until = 0.
            self.output.begin()
            if self.local:
                self.uri = self.output.uri
                self.claimed = False
                self.ours = False
            self.rx.guard.begin()
            self.update_guard()
            self.changed.set()
            LOG.info("%s AirPlay session started", self.name)
        elif kind in ("pause", "resume") and self.wanted:
            self.flush()
        elif kind == "stop" and self.wanted:
            self.wanted = False
            self.update_guard()
            if self.rx.on_block is not None:
                LOG.info("%s BlockAudio end %s", self.name, self.timeline.stats())
            self.flush()
            if self.local:
                self.output.close()
            # Only a just-ended session may close a late-confirmed stream.
            if not self.yielded and self.state not in OFFLINE:
                self.stop_before = time.monotonic() + (12 if not self.claimed else 3)
            self.pending = None
            self.changed.set()
            LOG.info("%s AirPlay session ended, %s, %s, %s", self.name,
                     self.rx.guard.summary(), self.output.summary(), self.handoff())
        elif kind == "volume" and self.wanted and not self.yielded:
            old, self.sender = self.sender, value
            elapsed = time.monotonic() - self.sent_at
            if old is None:
                # The first update is a default from the sender, not a user action.
                if self.sent is None:
                    self.sync()
            elif (old != value and elapsed > .35 and
                  not (self.sent is not None and abs(value-self.sent) <= 1 and elapsed < 2)):
                self.pending = value
                self.received_at = time.monotonic()
                self.changed.set()

    async def control(self):
        # Serialize starts and stops. A brief AirPlay flush keeps the same stream open.
        attempts = 0
        previous_session = -1
        while True:
            await self.changed.wait()
            self.changed.clear()
            if self._volume_timer:
                self._volume_timer.cancel()
                self._volume_timer = None
            if previous_session != self.session or self.state in OFFLINE:
                previous_session, attempts = self.session, 0
            if self.switching or self.state in OFFLINE:
                continue
            if self.direct and (not self.target or self.target.grouped):
                if self.wanted:
                    LOG.warning("DigitRadio: Sendspin player unavailable or grouped")
                continue
            if not self.wanted:
                if (time.monotonic() < self.stop_before and self.ours
                        and self.state in ("playing", "buffering", "paused")):
                    self.stop_before = 0.
                    await self.home.call(self.play_entity, "media_stop")
                    self.claimed = False
                continue
            if self.yielded:
                continue
            if not self.claimed:
                if attempts >= 4:
                    continue
                serial = self.session
                if self.direct:
                    # The normal DLNA player is never a fallback for this session.
                    if not self.direct_start_allowed():
                        LOG.warning("DigitRadio: waiting for free Sendspin output")
                        continue
                    attempts += 1
                    verified = await self.home.is_radio_player()
                    if (self.session != serial or not self.wanted or self.yielded or self.closing
                            or not self.direct or self.switching or not self.direct_start_allowed()):
                        continue
                    if not verified:
                        LOG.warning("DigitRadio: Sendspin target verification failed")
                        await asyncio.sleep(1)
                        self.changed.set()
                        continue
                else:
                    attempts += 1
                if not self.direct and self.companion and self.companion.active:
                    await self.companion.yield_to_radio()
                    if self.session != serial or not self.wanted or self.state in OFFLINE or self.yielded:
                        continue
                ok = await self.home.call(self.play_entity, "play_media", media_content_type="music",
                                          media_content_id=self.uri)
                if self.session != serial or not self.wanted or self.state in OFFLINE:
                    continue
                if ok:
                    self.claimed = True
                    LOG.info("%s live source requested%s", self.name, " via Sendspin" if self.direct else "")
                elif not self.ours:
                    await asyncio.sleep(min(attempts * 2, 6))
                    self.changed.set()
                    continue
            if self.ours and self.pending is not None:
                if self.direct and (self.state != "playing" or self.renderer_state in OFFLINE
                                    or any(e != self.entity for e in self.renderer_attrs.get("group_members") or ())
                                    or not self.companion.stream_owned):
                    if time.monotonic() - self.received_at < 3.:
                        self._volume_timer = asyncio.get_running_loop().call_later(.1, self.changed.set)
                    else:
                        self.pending = None
                    continue
                level, self.pending = self.pending, None
                if level != self.level:
                    self.received_at = time.monotonic()
                    await self.home.call(self.entity, "volume_set", volume_level=level/100)
                    await asyncio.sleep(.075)

    async def stop(self):
        self.closing = True
        if self._volume_timer:
            self._volume_timer.cancel()
        self.flush()
        self.update_guard()
        await self.rx.stop()
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        if (time.monotonic() < self.stop_before and self.ours
                and self.state in ("playing", "buffering", "paused")):
            with contextlib.suppress(TimeoutError):
                if not self.direct or (self.target and not self.target.grouped):
                    await asyncio.wait_for(self.home.call(self.play_entity, "media_stop"), 2)
        self.output.close()


def advertised_models(options):
    if "echo" in enabled_inputs(options) and options.get("echo_homepod_mini") is True:
        return {ENDPOINTS["echo"][0]: "AudioAccessory5,1"}
    return {}


class Runtime:
    def __init__(self, home, adv, live, *, blockaudio=False):
        self.blockaudio = blockaudio
        self.home, self.adv, self.live = home, adv, live
        self.rooms = {}
        self.companion = self.native = None
        self.faults = {}
        self.lock = asyncio.Lock()

    @staticmethod
    def free_port(port):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind((ANY,port))
            except OSError:
                return False
            return True

    def visible(self, room):
        return all((room.port, kind+"._tcp.local.") in self.adv._records
                   for kind in ("_airplay", "_raop"))

    async def open_room(self, key, cfg, flags, probe=False):
        native = self.native and self.native.active and key in ENDPOINTS
        if native:
            from directroom import DirectRoom
            room = DirectRoom(key, cfg, self.home, self.adv, self.native)
        else:
            room = Room(key, cfg, self.home, self.adv, self.live, blockaudio=self.blockaudio)
        room.configure(flags)
        if key == "radio" and not native:
            room.bind_companion(self.companion)
        self.home.rooms[room.entity] = self.rooms[key] = room
        try:
            if current := self.home.states.get(room.entity):
                room.state_change(current.get("s","unavailable"),current.get("a",{}))
            # A built-in receiver can also miss the initial HA subscription
            # when it only comes up on retry. watch() skips existing entries.
            await self.home.watch(room.entity)
            if room.target:
                await self.home.watch(room.sendspin_entity)
            room.task = asyncio.create_task(room.control())
            await room.rx.start()
            if probe:
                async with asyncio.timeout(12):
                    while not self.visible(room):
                        if not room.rx.healthy:
                            raise RuntimeError("AirPlay start failed")
                        await asyncio.sleep(.1)
            self.faults.pop(key,None)
        except BaseException:
            await self.close_room(key)
            raise

    async def close_room(self, key):
        if room := self.rooms.pop(key,None):
            try:
                # The stop command must still be authorized for the outgoing entity.
                await room.stop()
            finally:
                self.home.rooms.pop(room.entity,None)
                if room.target:
                    self.home.rooms.pop(room.sendspin_entity,None)
                    await self.home.unwatch(room.sendspin_entity)
                if room.local:
                    await self.home.unwatch(room.entity)
                await asyncio.sleep(0)
                await self.adv.withdraw(room.port)

    async def retry(self, key, cfg, flags):
        try:
            await self.open_room(key,cfg,flags)
        except Exception as exc:
            self.faults[key] = time.monotonic()+60
            LOG.warning("Waiting to retry %s (%s)",key,type(exc).__name__)

    async def commit(self, store, devices, flags):
        async with self.lock:
            affected = [k for k in dict.fromkeys([*store.devices,*devices])
                        if store.devices.get(k)!=devices.get(k)
                        or flags["adaptive_timing"]!=store.settings["adaptive_timing"]]
            if any(r.wanted and (k in affected or flags != store.settings)
                   for k,r in self.rooms.items()):
                raise Problem("Bitte zuerst die betroffene AirPlay-Wiedergabe beenden.",409)
            touched = []
            try:
                for key in affected:
                    if key in self.rooms and self.rooms[key].wanted:
                        raise Problem("AirPlay hat inzwischen gestartet.",409)
                    touched.append(key)
                    await self.close_room(key)
                    if key in devices:
                        await self.open_room(key,devices[key],flags,probe=True)
                store.save(devices, flags)
            except BaseException as exc:
                LOG.warning("Undoing device change (%s)",type(exc).__name__)
                for key in touched:
                    await self.close_room(key)
                    if key in store.devices:
                        await self.retry(key,store.devices[key],store.settings)
                if isinstance(exc,Problem) or not isinstance(exc,Exception):
                    raise
                raise Problem("Änderung zurückgenommen. AirPlay-Name oder Anschluss eventuell belegt.",503) from None
            for room in self.rooms.values():
                room.configure(flags)

    async def check(self, store):
        # One offline or conflicting new endpoint must never restart the others.
        async with self.lock:
            for key, cfg in store.devices.items():
                room = self.rooms.get(key)
                if room and room.target and room.sendspin_entity not in self.home.watching:
                    with contextlib.suppress(ConnectionError, TimeoutError, RuntimeError):
                        await self.home.watch(room.sendspin_entity)
                if room and room.entity not in self.home.watching:
                    with contextlib.suppress(ConnectionError, TimeoutError, RuntimeError):
                        await self.home.watch(room.entity)
                if room and (not room.rx.healthy or room.task.done() or not self.visible(room)):
                    await self.close_room(key)
                    room = None
                if not room and time.monotonic() >= self.faults.get(key,0):
                    await self.retry(key,cfg,store.settings)


def cleanup_retired_input(options, store):
    """Run only before any Sendspin store is opened, with explicit opt-in."""
    if options.get("forget_echo") is not True:
        return
    echo = options.get("echo", {})
    if (options.get("echo_enabled") is not False or "echo" in store.devices
            or options.get("migrate_once") or echo.get("entity") != "" or echo.get("provider") != ""):
        LOG.warning("Skipped cleanup: disable the first input and clear its assignments first.")
        return
    try:
        from directmanager import forget_echo
        removed = forget_echo()
        if "echo" in store.inactive:
            store.inactive.pop("echo")
            store.baseline_changed = True
        store.reconcile()
    except (ImportError, ValueError, OSError):
        LOG.warning("First input cleanup incomplete. Check the saved profile and file permissions.")
        return
    LOG.info("First input cleanup complete. Binding %s. Turn off forget_echo.",
             "removed" if removed else "already absent")


async def operate(stop, token, options):
    ip = lan_address()
    network = await asyncio.to_thread(supervisor_network)
    home = Home(token, sendspin_entity=options.get("sendspin_entity") or SENDSPIN_ENTITY, network=network)
    clock = NQPTP()
    store = Store(options)
    if any(d["entity"] == home.sendspin_entity for d in store.devices.values()):
        raise ValueError("Virtual player must not be a configured AirPlay destination")
    cleanup_retired_input(options, store)
    try:
        store.reconcile()
    except OSError:
        LOG.warning("Could not save changed Supervisor defaults. Active settings retained.")
    models = advertised_models(options)
    if "echo" in store.devices:
        LOG.info("Echo icon mode: %s", "HomePod mini" if models else "default")
    LOG.info("FIFO correction %s, diagnostics %s, adaptive timing %s, devices %d",
             store.settings["buffer_correction"],store.settings["buffer_diagnostics"],
             store.settings["adaptive_timing"],len(store.devices))
    async with Advertiser(ip,model_overrides=models) as adv, LiveServer() as live:
        runtime = Runtime(home,adv,live,blockaudio=options.get("blockaudio", True))
        try:
            from experimental.companion import Companion
            runtime.companion = Companion(runtime, ip, renderer_entity=store.devices["radio"]["entity"],
                                          echo_enabled="echo" in store.devices)
        except Exception as exc:
            LOG.warning("Optional Sendspin output unavailable (%s)", type(exc).__name__)
        if runtime.companion and runtime.blockaudio:
            try:
                from directmanager import DirectManager
                runtime.native = DirectManager(runtime, store, ip)
            except Exception as exc:
                LOG.warning("Optional direct sender unavailable (%s)",type(exc).__name__)
        panel = Panel(runtime,store)
        connection = None
        ui_started = False
        try:
            await clock.start()
            if runtime.native and runtime.native.preferred:
                connection = asyncio.create_task(home.run(initial=runtime.native.entities()))
                await runtime.native.bootstrap()
            for key,cfg in store.devices.items():
                if key not in runtime.rooms:
                    await runtime.retry(key,cfg,store.settings)
            if connection is None:
                connection = asyncio.create_task(home.run())
            if runtime.companion and not (runtime.native and runtime.native.active):
                runtime.companion.resume()
            try:
                await panel.start()
                ui_started = True
            except OSError:
                LOG.error("Ingress port unavailable. Audio receivers stay online.")
            announced = False
            while not stop.is_set():
                if not clock.healthy or connection.done() or lan_address()!=ip:
                    raise RuntimeError("Audio service unavailable or interface changed")
                if len(adv._records) == 2*len(store.devices) and not announced:
                    LOG.info("All %d AirPlay 2 endpoints advertised", len(store.devices))
                    announced = True
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), 10)
                if not stop.is_set():
                    await runtime.check(store)
                    if runtime.native and not panel.lock.locked():
                        await runtime.native.expire()
        finally:
            if ui_started:
                await panel.close()
            if runtime.native:
                await runtime.native.shutdown()
            if runtime.companion:
                await runtime.companion.stop()
            await asyncio.gather(*(r.stop() for r in list(runtime.rooms.values())),
                                 return_exceptions=True)
            if connection:
                connection.cancel()
                await asyncio.gather(connection,return_exceptions=True)
            await clock.stop()


async def main():
    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    token, options = os.environ.pop("SUPERVISOR_TOKEN"), settings()
    while not stop.is_set():
        try:
            await operate(stop, token, options)
        except Exception as exc:
            detail = str(exc)[:100] if type(exc) is RuntimeError else type(exc).__name__
            LOG.error("Restarting receivers in 10 s (%s)", detail)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), 10)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    asyncio.run(main())
