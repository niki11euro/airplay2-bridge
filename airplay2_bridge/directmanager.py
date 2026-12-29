"""Supervisor-only opt-in for independent, clocked Sendspin sessions."""
import asyncio
import contextlib
import json
import logging
import os
from pathlib import Path
import re
import secrets
import time
import tempfile

from aiohttp import web, ClientSession, ClientTimeout
from urllib.parse import urlsplit
from zeroconf.asyncio import AsyncServiceInfo
from zeroconf import IPVersion
from aiosendspin.server import SendspinServer
from aiosendspin.noise.trust_store import FileServerPairingStore, InMemoryServerPairingStore
from directnetwork import LOOPBACK
from directecho import connect_echo, PairRequired
from directradio import DirectRadio
from experimental.companion import stored_identity, _private_folder, _private_bytes, _sync_folder
from experimental.dlna_control import _validate
import migration
from panel import Problem

LOG = logging.getLogger("bridge.direct")
KEYS = ("echo", "radio")
SERVICE = "_sendspin._tcp.local."
TIMEOUT = 3600
FREE = ("idle", "off", "standby")
WAITING = "Direktstart wartet auf freie Geräte und eine Verbindung zu Home Assistant."



def binding(data):
    if (not isinstance(data, dict) or set(data) != {"service", "client_id"}
            or not isinstance(data["service"], str)
            or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9-]{0,62}", data["service"])
            or not isinstance(data["client_id"], str)
            or not re.fullmatch(r"[a-zA-Z0-9_-]{43}", data["client_id"])):
        raise Problem("Empfängerkennung ungültig.")
    return data


def _read_private_object(parent, name):
    """Use the same file ownership, size and link checks as the initial import."""
    def unique(items):
        obj = dict(items)
        if len(obj) != len(items):
            raise ValueError
        return obj

    try:
        raw, info = migration._read(parent, name, migration.LIMITS["direct-sendspin/" + name])
    except FileNotFoundError:
        return None, None
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=unique)
        if not isinstance(data, dict):
            raise ValueError
    except (ValueError, RecursionError):
        raise ValueError("Invalid private state") from None
    return data, info


def forget_echo(folder=Path("/data/direct-sendspin")):
    """Opt-in startup cleanup, before any service opens the pairing store.

    Commit the record removal before dropping the pin. After an interruption,
    a remaining pin still identifies the client and the operation can resume.
    """
    with contextlib.ExitStack() as stack:
        try:
            parent = migration._directory(stack, folder)
        except FileNotFoundError:
            return False
        profile, _ = _read_private_object(parent, "default.json")
        if profile is not None and (type(profile.get("version")) is not int
                                    or profile["version"] != 2 or "echo" in profile):
            raise ValueError("A radio-only profile is required")
        pin, pin_stat = _read_private_object(parent, "echo.json")
        if pin is None:
            return False
        try:
            client_id = binding(pin)["client_id"]
        except Problem:
            raise ValueError("Invalid receiver binding") from None

        # All three SDK tables are keyed by client ID. Keep every other client.
        pairings, original = _read_private_object(parent, "pairings.json")
        if pairings is not None:
            records = pairings.get("records")
            if not isinstance(records, dict) or any(
                not isinstance(record, dict) or record.get("client_id") != key
                for key, record in records.items()
            ):
                raise ValueError("Ambiguous pairing records")
            tables = [records]
            for name in ("staged_pairing_psks", "trusted_unpaired_clients"):
                table = pairings.get(name, {})
                if not isinstance(table, dict):
                    raise ValueError("Invalid pairing table")
                if client_id in table:
                    value = table[client_id]
                    if not isinstance(value, dict) or value.get("client_id", client_id) != client_id:
                        raise ValueError("Ambiguous pairing entry")
                tables.append(table)
            if any(client_id in table for table in tables):
                for table in tables:
                    table.pop(client_id, None)
                try:
                    body = json.dumps(pairings, separators=(",", ":"), ensure_ascii=False,
                                      allow_nan=False).encode("utf-8")
                except (ValueError, RecursionError):
                    raise ValueError("Invalid pairing store") from None
                if len(body) > migration.LIMITS["direct-sendspin/pairings.json"]:
                    raise ValueError("Oversized pairing store")
                temp = ".pairings-" + secrets.token_hex(12)
                with contextlib.ExitStack() as undo:
                    migration._write(parent, temp, body, undo)
                    for name, info in (("pairings.json", original), ("echo.json", pin_stat)):
                        if not os.path.samestat(info, os.stat(name, dir_fd=parent, follow_symlinks=False)):
                            raise ValueError("Private state changed")
                    os.replace(temp, "pairings.json", src_dir_fd=parent, dst_dir_fd=parent)
                    undo.pop_all()
                os.fsync(parent)
        migration._remove(parent, "echo.json", pin_stat)
        os.fsync(parent)
        return True


class DirectManager:
    def __init__(self, runtime, store, ip, folder=Path("/data/direct-sendspin")):
        self.runtime, self.store, self.ip, self.folder = runtime, store, ip, folder
        self.echo_enabled = "echo" in store.devices
        self.keys = KEYS if self.echo_enabled else ("radio",)
        self.active = self.busy = self.needs_pairing = False
        self.preferred = False
        self.default_profile = None
        self.retry_after = self.deadline = 0.
        self.error = ""
        self.peers = {}
        self.echo = self.radio = self.server = self.runner = self.job = None
        self.endpoint = None
        self.pinned = None
        if self.echo_enabled and folder.exists():
            try:
                _private_folder(folder)
                self.pinned = binding(json.loads(_private_bytes(folder/"echo.json", 512)))
            except (ValueError, Problem, OSError):
                self.error = "Bitte die Zuordnung zum Echo prüfen."

        self.default = folder/"default.json"
        if self.default.exists() or self.default.is_symlink():
            try:
                _private_folder(folder)
                saved = json.loads(_private_bytes(self.default, 2048))
                if (not self._available() or not isinstance(saved, dict)
                        or type(saved.get("version")) is not int
                        or type(saved.get("delay_ms")) is not int):
                    raise ValueError
                if not self.echo_enabled and saved["version"] == 1:
                    # Preserve the dual profile on disk for rollback. Never load
                    # the Echo credentials or subscribe to its former HA entity.
                    binding(saved.pop("echo"))
                    entities = saved["entities"]
                    if (not isinstance(entities, list) or len(entities) != 3
                            or not isinstance(entities[0], str)
                            or not re.fullmatch(r"media_player\.[a-z0-9_]+", entities[0])
                            or entities[0] in entities[1:]):
                        raise ValueError
                    saved.update(version=2, entities=entities[1:])
                if saved != self._profile():
                    raise ValueError
                self.default_profile = saved
                self.preferred = True
            except (ValueError, KeyError, OSError, RecursionError, Problem):
                self.error = "Direktstart aus. Bitte die Zuordnung und das gespeicherte Profil prüfen."

    def entities(self):
        return (*(self.store.devices[k]["entity"] for k in self.keys), self.runtime.home.sendspin_entity)

    def _profile(self):
        c = self.runtime.companion
        profile = dict(version=2, server=stored_identity(self.folder, create=False).peer_id,
                       entities=list(self.entities()), delay_ms=c.base_ms, codec=c.codec)
        if self.echo_enabled:
            profile.update(version=1, echo=self.pinned)
        return profile

    def _save_default(self, enabled):
        try:
            _private_folder(self.folder)
            if enabled:
                profile = self._profile()
                fd, tmp = tempfile.mkstemp(dir=self.folder, prefix=".default-")
                try:
                    with os.fdopen(fd,"w") as f:
                        json.dump(profile, f)
                        f.flush()
                        os.fsync(f.fileno())
                    os.replace(tmp,self.default)
                finally:
                    with contextlib.suppress(FileNotFoundError):
                        os.unlink(tmp)
            else:
                self.default.unlink(missing_ok=True)
            _sync_folder(self.folder)
        except (OSError,ValueError,KeyError):
            raise Problem("Direktstart konnte nicht gespeichert werden.",503) from None
        self.default_profile = profile if enabled else None
        self.preferred = enabled
        self.deadline = 0.
        self.error = ""

    def _bind(self, pin):
        pin = binding(pin)
        _private_folder(self.folder, create=True)
        if self.pinned and self.pinned != pin:
            raise Problem("Es ist bereits ein anderer Echo zugeordnet.", 409)
        tmp = self.folder/"echo.tmp"
        with os.fdopen(os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW, 0o600),"w") as f:
            json.dump(pin,f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp,self.folder/"echo.json")
        _sync_folder(self.folder)
        self.pinned = pin
        self.error = ""

    def _sources_free(self, *, automatic=False, physical_only=False):
        home = self.runtime.home
        if automatic and not home.ready.is_set():
            return False
        c = self.runtime.companion
        relay = c and c.relay
        if relay and (relay.playing or relay.current is not None or relay.jobs):
            return False
        for entity in self.entities():
            virtual = entity == home.sendspin_entity
            if virtual and physical_only:
                continue
            if virtual and not self.echo_enabled and home.ready.is_set() and entity not in home.states:
                # The MA fallback may never have registered on a radio-only installation.
                continue
            data = home.states.get(entity, {})
            if data.get("s") not in FREE and not (virtual and data.get("s") == "unavailable"):
                return False
            if any(x != entity for x in data.get("a",{}).get("group_members") or ()):
                return False
        return True

    def _idle(self, *, automatic=False):
        if not self.active and not self._sources_free(automatic=automatic):
            return False
        for k in self.keys:
            room = self.runtime.rooms.get(k)
            if not room or room.wanted or room.rx.active or room.closing:
                return False
            if not self.active:
                if (room._renderer_grouped or
                        (room.state not in FREE and not (k=="radio" and room.state=="unavailable"))):
                    return False
                if k == "radio" and (room.renderer_state not in ("idle","off","standby")
                                     or (room.target and room.target.grouped)):
                    return False
        return True

    def _available(self):
        c = self.runtime.companion
        return bool((not self.echo_enabled or self.pinned)
                    and self.runtime.blockaudio and c and c.direct and c.persistent
                    and c.codec == "l16" and c.delay_ms == c.base_ms
                    and (not self.preferred or (self.default_profile["delay_ms"] == c.base_ms
                         and self.default_profile["entities"] == list(self.entities()))))

    def status(self):
        def text(key):
            if key not in self.peers:
                return "Verbindet …" if self.busy else "Bereit" if self._available() else "Nicht verbunden"
            p = self.peers[key]
            if not p.is_connected or not p.available:
                return "Verbindung getrennt"
            room = self.runtime.rooms.get(key)
            if room and self.active and getattr(room,"issue",""):
                return room.issue
            if room and self.active and room.wanted:
                return "Spielt direkt" if room.snapshot()["route_ready"] else "Wartet auf Ausgabe"
            return "Gekoppelt" if key == "echo" else "Bereit über DLNA"
        return dict(active=self.active, available=self._available(), busy=self.busy,
                    preferred=self.preferred, ma_offsets={k:self.store.devices[k]["latency_ms"] for k in self.keys},
                    remaining_s=max(0,int(self.deadline-time.monotonic())), error=self.error,
                    needs_pairing=self.needs_pairing, echo_enabled=self.echo_enabled,
                    echo=text("echo") if self.echo_enabled else None, radio=text("radio"),
                    authenticated=bool(self.echo and self.echo.is_paired and self.echo.is_connected),
                    dlna=self.radio.stats() if self.radio else None)

    async def command(self,data):
        action = data.get("action")
        standard = {"revision","action"}
        if (type(data.get("revision")) is not int or data["revision"]!=self.store.revision
                or self.busy or self.runtime.lock.locked()):
            raise Problem("Einstellungen werden aktualisiert. Bitte kurz warten.",409)
        if not self.echo_enabled and action in ("bind", "pair"):
            raise Problem("Der Echo-Eingang ist deaktiviert.",409)
        if action=="bind" and not self.active and set(data) == standard | {"service","client_id"}:
            if not self._idle():
                raise Problem("Bitte zuerst beide AirPlay-Eingänge freigeben.",409)
            self._bind({k:data[k] for k in ("service","client_id")})
            return dict(ok=True)
        if action == "prefer" and set(data) == standard:
            if (not self.active or not self._available()
                    or (self.echo_enabled and (not self.echo or not self.echo.is_paired
                        or not self.echo.is_connected or not self.echo.available))
                    or not self.radio
                    or not self.radio.stats()["synced"] or not self.radio.stats()["connected"]
                    or any(k not in self.runtime.rooms for k in self.keys)):
                raise Problem("Bitte zuerst alle direkten Ausgänge verbinden.",409)
            self._save_default(True)
            LOG.info("Sendspin direkt als Standard gespeichert")
            return dict(ok=True)
        if action == "stop" and set(data) == standard and self.preferred and not self.active:
            self._save_default(False)
            return dict(ok=True)
        if action=="pair":
            if (not self.needs_pairing or set(data)!=standard | {"token"}
                    or not isinstance(data["token"],str) or not 1<=len(data["token"])<=512):
                raise Problem("Ungültige Kopplungsanfrage.")
        elif action not in ("start","stop") or set(data)!=standard:
            raise Problem("Unbekannte Aktion.")
        if self.active != (action=="stop") or (not self.active and not self._available()):
            raise Problem("Sendspin direkt nicht verfügbar. Bitte den Zustand prüfen.",409)
        if not self._idle():
            raise Problem("Bitte die Bridge-Eingänge in AirPlay abwählen und die Player freigeben.",409)
        self.busy = True
        self.error = ""
        self.job = asyncio.create_task(self._switch(action, data.get("token")))
        return dict(ok=True)

    async def _registry_url(self):
        # The ESPHome device registry is independent of multicast. A name match
        # only locates a candidate. The pinned Sendspin identity still has to pair.
        service = binding(self.pinned)["service"].lower()
        template = ("{% set ns = namespace(h=[]) %}"
                    "{% for d in integration_entities('esphome')|map('device_id')|reject('none')|unique %}"
                    "{% if device_attr(d,'manufacturer') == 'hassmic' and "
                    "device_attr(d,'name')|lower|replace(' ','-') == '" + service + "' %}"
                    "{% set ns.h=ns.h + [device_attr(d,'configuration_url')] %}"
                    "{% endif %}{% endfor %}{{ ns.h|to_json }}")
        async with ClientSession(timeout=ClientTimeout(total=4)) as session:
            async with session.post("http://supervisor/core/api/template",
                    headers={"Authorization":"Bearer "+self.runtime.home.token},
                    allow_redirects=False, json={"template":template}) as resp:
                if resp.status!=200:
                    raise Problem("Das Geräteverzeichnis ist nicht verfügbar.")
                rows = json.loads(await resp.text())
        if not isinstance(rows,list) or len(rows)!=1 or not isinstance(rows[0],str):
            raise Problem("Echo im Geräteverzeichnis nicht eindeutig.")
        ip = _validate(rows[0])
        if urlsplit(rows[0]).port != 28931 or ip==self.ip:
            raise Problem("Unbekannter Echo-Gerätetyp.")
        LOG.info("Sendspin direkt: Echo aus ESPHome-Geräteverzeichnis")
        return f"ws://{ip}:28928/sendspin"

    async def _url(self):
        info = AsyncServiceInfo(SERVICE, self.pinned["service"]+"."+SERVICE)
        if not await info.async_request(self.runtime.adv._zc.zeroconf, 2300):
            return await self._registry_url()
        addresses = info.parsed_addresses(IPVersion.V4Only)
        if (len(addresses)!=1 or info.properties.get(b"path",b"/sendspin") != b"/sendspin"
                or not info.port or info.port < 1024):
            raise Problem("Sendspin-Adresse des Echos ist unklar.")
        ip = addresses[0]
        _validate(f"http://{ip}/")
        if ip == self.ip:
            raise Problem("Echo und Bridge müssen verschiedene Adressen haben.")
        return f"ws://{ip}:{info.port}/sendspin"

    async def _connect(self, token, *, automatic=False):
        if automatic and (not self._available() or self._profile() != self.default_profile):
            raise Problem("Direktprofil geändert. Bitte die Zuordnung prüfen.",409)
        if self.echo_enabled:
            url = await self._url()
            pairings = await FileServerPairingStore.open(self.folder/"pairings.json")
            if automatic and await pairings.record_by_client_id(self.pinned["client_id"]) is None:
                raise PairRequired()
        else:
            # Only the ephemeral radio client on loopback may connect.
            pairings = InMemoryServerPairingStore()
        identity = stored_identity(self.folder, create=not automatic)
        self.server = SendspinServer(asyncio.get_running_loop(), identity,
                                     "AirPlay Bridge Direkt", pairing_store=pairings)
        # Never publish a competing server. The only inbound socket is loopback.
        app = web.Application()
        app.router.add_get(self.server.API_PATH,self.server.on_client_connect)
        self.runner = web.AppRunner(app, access_log=None)
        await self.runner.setup()
        await web.TCPSite(self.runner, LOOPBACK, 0).start()
        port = self.runner.addresses[0][1]
        c = self.runtime.companion
        self.radio = DirectRadio(self.ip, delay_ms=c.delay_ms, codec=c.codec, renderer_entity=c.renderer_entity)
        await self.server.approve_unpaired(self.radio.client_id)
        await self.radio.start(f"ws://{LOOPBACK}:{port}/sendspin")
        async with asyncio.timeout(4):
            while True:
                p = self.server.get_client(self.radio.client_id)
                if (p and p.available and p.is_connected and p.roles_by_family("player")
                        and not p.awaits_role_state("player")):
                    break
                await asyncio.sleep(.025)
        self.peers["radio"] = p
        if not self._sources_free(automatic=automatic, physical_only=True):
            raise Problem(WAITING,409)
        if not self.echo_enabled:
            LOG.info("Sendspin direkt: radio local, %d ms", c.delay_ms)
            return
        self.endpoint = url
        self.echo = await connect_echo(self.server, url, self.pinned["client_id"], self.runtime.home,
                                       token, automatic=automatic)
        if not self.echo.is_paired or self.echo.group is p.group:
            raise Problem("Keine zwei unabhängigen Sendspin-Ausgänge.")
        self.peers["echo"] = self.echo
        self.needs_pairing = False
        LOG.info("Sendspin direkt: Echo authenticated, radio local, independent streams, %d ms", c.delay_ms)

    async def _release(self):
        self.peers.clear()
        if self.server and self.endpoint:
            self.server.disconnect_from_client(self.endpoint)
        if self.radio:
            with contextlib.suppress(Exception):
                await self.radio.close()
        if self.server:
            if self.radio:
                with contextlib.suppress(Exception):
                    await self.server.revoke_unpaired(self.radio.client_id)
            with contextlib.suppress(Exception):
                await self.server.close()
        if self.runner:
            with contextlib.suppress(Exception):
                await self.runner.cleanup()
        self.echo = self.radio = self.server = self.runner = self.endpoint = None

    async def _restore(self):
        for k in self.keys:
            await self.runtime.close_room(k)
        self.active = False
        self.deadline = 0.
        await self._release()
        for k in self.keys:
            await self.runtime.retry(k,self.store.devices[k],self.store.settings)
        self.runtime.companion.resume()
        LOG.info("Sendspin direkt beendet. Gespeicherte Ausgänge wieder aktiv.")

    async def bootstrap(self):
        # Wait for the initial HA snapshot before creating any of the receivers.
        if not self.preferred:
            return
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self.runtime.home.ready.wait(), 8)
        if not self._sources_free(automatic=True):
            self.error = WAITING
            return
        self.busy = True
        await self._switch("auto", None, boot=True)

    async def _switch(self, action, token, *, boot=False):
        automatic = action == "auto"
        try:
            async with self.runtime.lock:
                if not boot and not self._idle(automatic=automatic):
                    self.error = WAITING
                    return
                if action == "stop":
                    if self.preferred:
                        self._save_default(False)
                    await self._restore()
                    return
                try:
                    async with asyncio.timeout(55):
                        if not boot:
                            for k in self.keys:
                                room = self.runtime.rooms[k]
                                if (room.wanted or room.rx.active or room.closing or
                                        not self._sources_free(automatic=automatic)):
                                    # The other input may have started while we
                                    # closed the first one. Leave it untouched.
                                    for key in self.keys:
                                        if key not in self.runtime.rooms:
                                            await self.runtime.retry(key,self.store.devices[key],self.store.settings)
                                    self.error = WAITING
                                    return
                                await self.runtime.close_room(k)
                            await self.runtime.companion.stop()
                        await self._connect(token, automatic=automatic)
                        self.active = True
                        self.error = ""
                        self.deadline = 0. if self.preferred else time.monotonic()+TIMEOUT
                        for k in self.keys:
                            await self.runtime.open_room(k,self.store.devices[k],self.store.settings,probe=True)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    LOG.warning("Sendspin direkt nicht gestartet (%s)", type(exc).__name__)
                    if isinstance(exc,PairRequired):
                        self.needs_pairing = True
                        self.error = "Echo-Kopplung erforderlich. Bisherige Ausgänge wieder aktiv."
                    elif isinstance(exc,Problem):
                        self.error = str(exc)
                    else:
                        self.error = "Direktstart fehlgeschlagen. Die bisherigen Ausgänge bleiben verfügbar."
                    self.retry_after = time.monotonic()+90
                    if boot:
                        for k in self.keys:
                            await self.runtime.close_room(k)
                        self.active = False
                        await self._release()
                    else:
                        await self._restore()
        except Exception as exc:
            self.error = "Fehler beim Umschalten. Bitte die Bridge neu starten."
            LOG.error("Sendspin route transition failed (%s)",type(exc).__name__)
        finally:
            self.busy = False

    async def expire(self):
        if self.busy or self.runtime.lock.locked():
            return
        if self.preferred:
            if (not self.active and self._available() and not self.needs_pairing
                    and time.monotonic() >= self.retry_after and self._idle(automatic=True)):
                self.busy = True
                self.job = asyncio.create_task(self._switch("auto",None))
            return
        if self.active and time.monotonic()>=self.deadline and self._idle():
            await self.command(dict(action="stop",revision=self.store.revision))

    async def shutdown(self):
        if self.job and not self.job.done():
            self.job.cancel()
            await asyncio.gather(self.job,return_exceptions=True)
        if self.active:
            for k in self.keys:
                await self.runtime.close_room(k)
            self.active = False
        await self._release()
