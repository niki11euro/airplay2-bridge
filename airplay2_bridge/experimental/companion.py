"""Opt-in output only. A saved profile reconnects the player, never starts media."""
import asyncio
from directnetwork import LOOPBACK, SSDP_GROUP
from contextlib import suppress
from dataclasses import asdict
import json
import logging
import os
from pathlib import Path
import re
import secrets
import socket
import stat
import tempfile
import time
from urllib.parse import urlsplit

from aiosendspin.noise import Identity, InMemoryClientPairingStore

from .audio import TRIM_LIMIT_MS
from .dlna_control import DlnaControl, DlnaError, DlnaBusy, _validate
from .relay import player, Relay, Stats

LOG = logging.getLogger("bridge.sendspin")
SESSION_SECONDS = 3600
LIVE_BUFFER_MS = 500
RETRY_SECONDS = 1
MAX_RETRY_SECONDS = 30
HEALTH_SECONDS = 30
LOCAL_SERVER = f"ws://{LOOPBACK}:8927/sendspin"
RADIO_TAKEOVER = ("Direktes AirPlay am Radio hat den Test beendet. Für die Wiedergabe in einer Gruppe "
                  "das Radio in AirPlay abwählen und den Test erneut starten.")
RADIO_PAUSE = "Direktes AirPlay am Radio läuft. Sendspin verbindet sich danach automatisch."


def renderer_id(entity):
    match = re.fullmatch(r"media_player\.digitradio580_([a-f0-9]{12})", entity)
    if not match:
        raise ValueError("Für dieses Radio ist keine eindeutige Gerätekennung hinterlegt.")
    return "uuid:3DCC7100-F76C-11DD-87AF-" + match[1].upper()


def reply(packet, sender, udn):
    fields = {k.strip().lower(): v.strip() for k,v in
              (line.split(":",1) for line in packet.decode("latin1").splitlines() if ":" in line)}
    if fields.get("usn","").split("::")[0].lower() != udn.lower():
        return None
    loc = fields.get("location","")
    try:
        _validate(loc, host=sender)
        parts = urlsplit(loc)
        if parts.port == 8080 and parts.path == "/dd.xml":
            return loc
    except DlnaError:
        pass
    return None


async def discover(bind, udn):
    loop = asyncio.get_running_loop()
    packet = (f'M-SEARCH * HTTP/1.1\r\nHOST: {SSDP_GROUP}:1900\r\n'
              'MAN: "ssdp:discover"\r\nMX: 2\r\nST: '+udn+'\r\n\r\n').encode()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as so:
        so.setblocking(False)
        so.bind((bind, 0))
        so.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(bind))
        so.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
        for _ in range(2):
            await loop.sock_sendto(so, packet, (SSDP_GROUP, 1900))
            with suppress(TimeoutError):
                async with asyncio.timeout(2.7):
                    while True:
                        raw, addr = await loop.sock_recvfrom(so, 8192)
                        if (loc := reply(raw, addr[0], udn)):
                            return loc
    raise DlnaError("No matching renderer")


def _private_folder(folder, *, create=False):
    if create:
        folder.mkdir(mode=0o700,parents=False,exist_ok=True)
    if folder.is_symlink() or not folder.is_dir() or folder.stat().st_mode & 0o077:
        raise ValueError("A dedicated private state directory is required")


def _private_bytes(path, limit):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
        info = os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_size > limit:
            raise ValueError("Unsafe state file")
        return f.read(limit + 1)


def _sync_folder(folder):
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def stored_identity(folder, *, create=True):
    _private_folder(folder, create=create)
    f=folder/"player.key"
    if create and not f.exists():
        identity=Identity.generate()
        with os.fdopen(os.open(f,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),"wb") as w:
            w.write(identity.private_bytes)
            w.flush()
            os.fsync(w.fileno())
        _sync_folder(folder)
        return identity
    return Identity.from_private_bytes(_private_bytes(f, 32))


def _read_profile(folder, entity):
    path = folder / "profile.json"
    if not path.exists() and not path.is_symlink():
        return None
    _private_folder(folder)
    profile = json.loads(_private_bytes(path, 2048))
    if (not isinstance(profile, dict)
            or set(profile) != {"version","enabled","direct","codec","delay_ms","renderer","player"}
            or type(profile["version"]) is not int or profile["version"] != 1
            or type(profile["enabled"]) is not bool or type(profile["direct"]) is not bool
            or (profile["direct"] and not profile["enabled"])
            or profile["codec"] not in ("mp3","l16")
            or type(profile["delay_ms"]) is not int or not 0 <= profile["delay_ms"] <= 3000
            or not isinstance(entity, str) or profile["renderer"] != entity
            or profile["player"] != stored_identity(folder, create=False).peer_id):
        raise ValueError("Unusable Sendspin profile")
    renderer_id(entity)
    return profile


def _write_profile(folder, profile):
    _private_folder(folder)
    fd, tmp = tempfile.mkstemp(dir=folder, prefix=".profile-")
    try:
        with os.fdopen(fd,"w",encoding="utf-8") as f:
            json.dump(profile, f, separators=(",",":"))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, folder / "profile.json")
        _sync_folder(folder)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(tmp)


class Companion:
    def __init__(self, runtime, bind, folder=Path("/data/sendspin-test"), *, renderer_entity=None,
                 echo_enabled=True):
        self.runtime, self.bind, self.folder = runtime, bind, folder
        self.echo_enabled = echo_enabled
        self.task = self.client = self.relay = None
        self.end = asyncio.Event()
        self._lost = asyncio.Event()
        self._released = asyncio.Event()
        self._released.set()
        self._deadline = None
        self.until = 0
        self.stage = ""
        self.renderer_entity = renderer_entity or self._physical()
        try:
            self._profile = _read_profile(folder, self.renderer_entity)
        except (ValueError, OSError, RecursionError):
            self._profile = None
            self.stage = "Sendspin-Profil passt nicht zum Gerät oder ist nicht lesbar. Automatik aus."
            LOG.warning("Saved Sendspin profile cannot be used")
        self.session, self.seq = "", 0
        self.codec, self.delay_ms = "l16", 400
        if self._profile:
            self.codec, self.delay_ms = self._profile["codec"], self._profile["delay_ms"]
        self.base_ms = self.delay_ms
        self.stats = Stats()

    def _physical(self):
        room = self.runtime.rooms.get("radio")
        return room and (getattr(room, "renderer_entity", None) or room.entity)

    @property
    def persistent(self):
        return bool(self._profile and self._profile["enabled"])

    @property
    def direct(self):
        return self.persistent and self._profile["direct"]

    @property
    def stream_owned(self):
        """Local evidence of a successful Play and ongoing transfer to this renderer."""
        out = self.relay and self.relay.current
        return bool(out and self._adjustable() and not out.first and not out.ended.is_set()
                    and out.writer and not out.writer.is_closing()
                    and self.relay.device._ours == self.relay.url + out.path)

    @property
    def active(self):
        return bool(self.task and not self.task.done())

    @property
    def min_ms(self):
        return max(0, self.base_ms - TRIM_LIMIT_MS)

    @property
    def max_ms(self):
        return min(3000, self.base_ms + TRIM_LIMIT_MS)

    def _adjustable(self):
        return bool(self.active and self.relay and self.client and self.client.connected
                    and not self._lost.is_set() and not self.end.is_set()
                    and (self.persistent or time.monotonic() < self.until) and self._radio_free())

    def _check_current(self, session, seq, delay_ms):
        if (not isinstance(session, str) or not session or session != self.session
                or type(seq) is not int or seq != self.seq):
            raise ValueError("Der Test oder sein Vorlauf hat sich geändert. Bitte neu laden.")
        if type(delay_ms) is not int or not self.min_ms <= delay_ms <= self.max_ms:
            raise ValueError(f"Bitte einen Vorlauf von {self.min_ms} bis {self.max_ms} ms wählen.")
        if not self._adjustable():
            raise ValueError("Der Testplayer ist gerade nicht verbunden oder der Test endet.")

    def tune(self, session, seq, delay_ms):
        """Only change the relay target. Keep the negotiated Sendspin timeline intact."""
        self._check_current(session, seq, delay_ms)
        self.relay.set_trim(delay_ms - self.base_ms)
        self.delay_ms = delay_ms
        self.seq += 1

    def _save(self, profile):
        try:
            _write_profile(self.folder, profile)
        except (ValueError, OSError):
            raise ValueError("Das Sendspin-Profil konnte nicht gespeichert werden.") from None
        self._profile = profile
        self.seq += 1

    def persist(self, session, seq, delay_ms, direct=False):
        """Commit only the heard target. Do not restart or retime the current SDK session."""
        self._check_current(session, seq, delay_ms)
        if type(direct) is not bool or (self.persistent and direct != self.direct):
            raise ValueError("Zum Ändern der AirPlay-Route zuerst den Dauerbetrieb beenden.")
        if delay_ms != self.delay_ms or delay_ms != self.base_ms + self.relay.applied_trim_ms:
            raise ValueError("Bitte warten, bis der gewählte Vorlauf übernommen wurde.")
        try:
            player_id = stored_identity(self.folder, create=False).peer_id
        except (OSError, ValueError):
            raise ValueError("Die gespeicherte Player-Identität ist nicht lesbar.") from None
        if player_id != self.client.identity.peer_id:
            raise ValueError("Die gespeicherte Player-Identität hat sich geändert.")
        self._save(dict(version=1, enabled=True, direct=direct, codec=self.codec, delay_ms=delay_ms,
                        renderer=self.renderer_entity, player=player_id))
        if self._deadline is not None:
            self._deadline.reschedule(None)

    async def disable(self):
        """Persist the opt-out first. A failed write must not promise a lasting change."""
        if self.persistent:
            self._save(dict(self._profile, enabled=False, direct=False))
        await self.stop()
        if self._profile:
            self.codec = self._profile["codec"]
            self.base_ms = self.delay_ms = self._profile["delay_ms"]
            self.stage = "Sendspin-Dauerbetrieb deaktiviert."

    def status(self):
        synced = bool(self.client and self.client.is_time_synchronized())
        stage = self.stage
        if self.active and self.end.is_set():
            stage = "Test wird beendet …"
        elif self.active and self._radio_airplay():
            stage = RADIO_PAUSE if self.persistent else RADIO_TAKEOVER
        elif self.active and self.relay and self.client.connected and not self._lost.is_set():
            output = self.relay.current
            if not synced:
                stage = "Sendspin gleicht die Uhr ab …"
            elif output is None and self.direct:
                stage = "DigitRadio ist über Sendspin bereit."
            elif output is None and not self.echo_enabled:
                stage = "Bereit. In Music Assistant den Radioplayer auswählen und Musik abspielen."
            elif output is None:
                stage = ("Bereit. In Music Assistant eine Gruppe starten oder den "
                         "Testplayer mit dem Echo gruppieren und Musik abspielen.")
            elif output.ended.is_set():
                stage = "Der Radiostream wurde beendet. Wiedergabe stoppen und erneut starten."
            elif output.first:
                stage = "DigitRadio öffnet den Stream …"
            else:
                stage = ("DigitRadio ruft Audio ab." if self.persistent or not self.echo_enabled else
                         "DigitRadio ruft Audio ab. Bitte beide Lautsprecher vergleichen.")
        applied = self.base_ms + self.relay.applied_trim_ms if self.relay else self.delay_ms
        return dict(active=self.active, stage=stage, codec=self.codec, delay_ms=self.delay_ms,
                    session=self.session, seq=self.seq, base_ms=self.base_ms,
                    min_ms=self.min_ms, max_ms=self.max_ms, applied_ms=applied,
                    adjustable=self._adjustable(),
                    synced=synced, live_buffer_ms=LIVE_BUFFER_MS, stats=asdict(self.stats),
                    persistent=self.persistent, direct=self.direct,
                    saved_ms=self._profile["delay_ms"] if self._profile else None,
                    saved_codec=self._profile["codec"] if self._profile else None,
                    remaining=None if self.persistent else (
                        max(0, round(self.until-time.monotonic())) if self.active else 0))

    def start(self, codec, delay):
        if self.active or self.persistent:
            raise ValueError("Ein Sendspin-Test läuft bereits.")
        if codec not in ("l16", "mp3") or type(delay) is not int or not 0 <= delay <= 3000:
            raise ValueError("Bitte Format und Vorlauf von 0 bis 3000 ms prüfen.")
        for key in (("echo", "radio") if self.echo_enabled else ("radio",)):
            room = self.runtime.rooms.get(key)
            if (not room or room.closing or room.wanted or room.rx.active
                    or room.state not in ("idle", "off", "standby")):
                raise ValueError("Bitte zuerst die Wiedergabe beenden und auf Bereitschaft warten.")
        if self.renderer_entity != self._physical():
            raise ValueError("Das konfigurierte Radio hat sich geändert.")
        self._begin(codec, delay)

    def resume(self):
        """Restore availability independently of the Echo's playback state."""
        if self.persistent and not self.active:
            self._begin(self._profile["codec"], self._profile["delay_ms"])

    def _begin(self, codec, delay):
        udn = renderer_id(self.renderer_entity)
        self.session, self.seq = secrets.token_hex(16), 0
        self.base_ms = delay
        self.codec, self.delay_ms = codec, delay
        self.stats = Stats()
        self.until = time.monotonic() + SESSION_SECONDS
        self.end.clear()
        self._lost = asyncio.Event()
        self.stage = "Suche das konfigurierte DigitRadio …"
        self.task = asyncio.create_task(self._run(udn))

    async def yield_to_radio(self):
        """Wait for teardown before a regular AirPlay stream may claim the renderer."""
        if not self.active or self.direct:
            return
        if not self.persistent:
            await self.stop()
        elif not self._released.is_set():
            self._lost.set()
            await self._released.wait()

    async def stop(self):
        if self.active:
            if self._radio_airplay():
                self.stage = RADIO_TAKEOVER
            self.end.set()
            # A normal stop permits URI checks and the client's leave message.
            try:
                await asyncio.wait_for(asyncio.shield(self.task), 8)
            except TimeoutError:
                self.task.cancel()
                await asyncio.gather(self.task, return_exceptions=True)

    def _radio_free(self):
        room = self.runtime.rooms.get("radio")
        return room and not room.closing and self._physical() == self.renderer_entity and not self._radio_airplay()

    def _radio_airplay(self):
        room = self.runtime.rooms.get("radio")
        return not self.direct and room and (room.wanted or room.rx.active)

    async def _run(self, udn):
        try:
            async with asyncio.timeout(None if self.persistent else SESSION_SECONDS) as deadline:
                self._deadline = deadline
                retry = RETRY_SECONDS
                while not self.end.is_set():
                    if self._radio_airplay() and self.persistent:
                        self.stage = RADIO_PAUSE
                        # Waiting for the local receiver costs no network traffic.
                        # Check promptly again once the user releases the radio.
                        with suppress(TimeoutError):
                            await asyncio.wait_for(self.end.wait(), .5)
                        retry = RETRY_SECONDS
                        continue
                    if not self._radio_free():
                        self.stage = "Warte auf das konfigurierte Radio."
                    else:
                        started_at = time.monotonic()
                        try:
                            await self._attempt(udn)
                        finally:
                            if self.persistent and self.client is not None:
                                self.base_ms = self.delay_ms = self._profile["delay_ms"]
                            self.client = self.relay = None
                            self._released.set()
                        if time.monotonic() - started_at >= 60:
                            retry = RETRY_SECONDS
                    if self.end.is_set() or not self.persistent:
                        return
                    # Preserve the session across retries so an offline player can
                    # still be disabled. Never carry unconfirmed trims into a new SDK.
                    self.stage += " Automatischer Verbindungsversuch folgt."
                    with suppress(TimeoutError):
                        await asyncio.wait_for(self.end.wait(), retry)
                    retry = min(MAX_RETRY_SECONDS, retry * 2)
        except TimeoutError:
            self.stage = "Zeitlimit erreicht. Der Test ist beendet."
        finally:
            self._deadline = None
            self.client = self.relay = None
            self._released.set()
            if self._radio_airplay() and not self.persistent:
                self.stage = RADIO_TAKEOVER
            elif self.end.is_set() and self.stage != RADIO_TAKEOVER:
                self.stage = "Test beendet."
            LOG.info("Sendspin test finished %s", self.stats)

    async def _attempt(self, udn):
        try:
            self.stage = "Suche das konfigurierte DigitRadio …"
            location = await discover(self.bind, udn)
            if self.end.is_set() or not self._radio_free():
                return
            self.stage = "Prüfe Gerät und Wiedergabe …"
            async with DlnaControl(location, expected_model="DigitRadio580", expected_udn=udn) as d:
                if await d._state() not in ("STOPPED","NO_MEDIA_PRESENT"):
                    raise DlnaBusy("Busy")
                if self.end.is_set() or not self._radio_free():
                    return
                self._lost = asyncio.Event()
                self._released.clear()
                await self._serve(d, urlsplit(location).hostname)
        except DlnaBusy:
            self.stage = "Das Radio wird bereits verwendet."
        except DlnaError:
            self.stage = "DigitRadio nicht eindeutig erreichbar. Netzwerk und Bereitschaft prüfen."
        except Exception as exc:
            self.stage = "Start fehlgeschlagen. Sendspin in Music Assistant prüfen."
            LOG.warning("Test unavailable (%s)", type(exc).__name__)

    async def _serve(self, device, peer):
        self.stage = "Verbinde den lokalen Gastplayer …"
        ident = await asyncio.to_thread(stored_identity, self.folder, create=not self.persistent)
        if self.persistent and ident.peer_id != self._profile["player"]:
            raise ValueError("Player identity changed")
        # Guest only for this playback-only client, outbound to the local HA
        # host. No source role, mDNS client service or inbound Sendspin socket.
        c = self.client = player(ident, InMemoryClientPairingStore(),
                                 delay_ms=self.base_ms, live_buffer_ms=LIVE_BUFFER_MS)
        await c.set_unpaired_access(enabled=True)
        c.add_disconnect_listener(self._lost.set)
        async with Relay(c, device, self.bind, peer, codec=self.codec, observe=True) as relay:
            self.relay, self.stats = relay, relay.stats
            connected = False
            try:
                if self.end.is_set() or self._lost.is_set() or not self._radio_free():
                    return
                async with asyncio.timeout(6):
                    await c.connect(LOCAL_SERVER)
                connected = True
                LOG.info("Sendspin test connected, %s, downstream %d ms", self.codec, self.base_ms)
                check_at = time.monotonic() + HEALTH_SECONDS
                while not self.end.is_set():
                    if self._lost.is_set() or not c.connected:
                        self.stage = "Verbindung zu Music Assistant beendet."
                        break
                    if not self._radio_free():
                        self.stage = "Radio nicht mehr verfügbar."
                        if self._radio_airplay():
                            self.stage = RADIO_PAUSE if self.persistent else RADIO_TAKEOVER
                        break
                    if self.persistent:
                        # The MA socket can stay healthy through a renderer reboot
                        # or DHCP change. Rediscover before accepting more audio.
                        out = relay.current
                        if (out and out.ended.is_set()) or (not out and relay.stats.errors):
                            raise DlnaError("Renderer stream lost")
                        if time.monotonic() >= check_at:
                            if await device._description() != (device._service, device._control):
                                raise DlnaError("Renderer endpoint changed")
                            check_at = time.monotonic() + HEALTH_SECONDS
                    with suppress(TimeoutError):
                        await asyncio.wait_for(self.end.wait(), .2)
            finally:
                self._lost.set()
                if connected and self.persistent:
                    # Invalidate outstanding edits once on disconnect. Keep
                    # disable available across further failed connection attempts.
                    self.seq += 1
                if c.connected:
                    with suppress(Exception):
                        async with asyncio.timeout(1):
                            await c.send_leave()
                await c.disconnect()
