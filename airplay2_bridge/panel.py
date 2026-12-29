"""Supervisor-only UI, local configuration and per-device controls."""
import asyncio
from copy import deepcopy
import json
import logging
import os
from pathlib import Path
import re
import secrets
import time

from aiohttp import web, ClientSession, ClientTimeout
from controls import SENDSPIN_ENTITY

LOG = logging.getLogger("bridge.ui")
VERSION = "2.9.2"
AUDITION_TTL = 30 * 60
# Temporary PCM delay -> maximum absolute residual for a regular match.
# Applying a correction still requires the separate fine-adjustment checks.
PROBES = {220: 180, 240: 180, 260: 180, 450: 320, 480: 320, 420: 320}
BASE_KEYS = ("echo", "radio")
FLAGS = ("buffer_correction", "buffer_diagnostics", "adaptive_timing")
ROUND_CODES = ("ok", "coarse", "music", "reference", "weak", "target", "ambiguous", "unstable",
               "outside", "clipping", "interrupted")
BASE = Path(__file__).with_name("ui")
ASSETS = {"index.html":"text/html","style.css":"text/css",
          "walk.js":"text/javascript","walk-session.js":"text/javascript",
          "app.js":"text/javascript","meter.js":"text/javascript"}
CATALOG = """{%- set ns = namespace(result=[]) -%}
{%- for p in states.media_player if p.entity_id in integration_entities('music_assistant') -%}
{%- if (p.attributes.get('supported_features',0)|int(0)|bitwise_and(512)) and p.state not in ['unavailable','unknown'] -%}
{%- set ns.result = ns.result + [dict(entity=p.entity_id,name=p.name)] -%}
{%- endif -%}
{%- endfor -%}
{{ ns.result | to_json }}"""


def enabled_inputs(options):
    enabled = options.get("echo_enabled", True)
    if type(enabled) is not bool:
        raise ValueError("Check echo_enabled")
    return BASE_KEYS if enabled else ("radio",)


class Problem(Exception):
    def __init__(self, message, status=400):
        self.status = status
        super().__init__(message)


def valid_device(cfg):
    name, delay = cfg.get("name"), cfg.get("latency_ms")
    if (not isinstance(name, str) or not re.fullmatch(r"[\w -]{1,35}", name)
            or name != name.strip() or len(name.encode()) > 46):
        raise Problem("Bitte einen kurzen Namen mit Buchstaben oder Zahlen eingeben.")
    if type(delay) is not int or not -1900 <= delay <= 2000:
        raise Problem("Der Zeitwert muss zwischen −1900 und +2000 ms liegen.")
    if not re.fullmatch(r"media_player\.[a-z0-9_]+", str(cfg.get("entity", ""))):
        raise Problem("Ungültiger Lautsprecher.")


def validate(devices):
    for key, cfg in devices.items():
        valid_device(cfg)
        if key not in BASE_KEYS:
            if (not re.fullmatch("zone_[0-9a-f]{12}",key)
                    or set(cfg) != {"entity","port","name","latency_ms"}
                    or type(cfg["port"]) is not int or not 17600 <= cfg["port"] < 17700):
                raise Problem("Ungültiger AirPlay-Eingang.")
    for field in ("name", "entity", "port"):
        values = [str(c[field]).casefold() for c in devices.values() if field in c]
        if len(set(values)) < len(values):
            raise Problem("Dieser Name oder Lautsprecher wird bereits verwendet.", 409)


class Store:
    def __init__(self, options, path=Path("/data/bridge.json")):
        self.path = path
        self.defaults = {k: options.get(k,k!="buffer_diagnostics") for k in FLAGS}
        self.base = {k: {field:options[k][field] for field in ("name","latency_ms")}
                     for k in BASE_KEYS}
        self.revision = 0
        self.baseline_changed = False
        self.devices = {k:dict(options[k]) for k in enabled_inputs(options)}
        self.inactive = {}
        self.settings = dict(self.defaults)
        if path.is_file():
            saved = json.loads(path.read_text())
            self.revision = saved["revision"]
            defaults = saved.get("defaults", {})
            self.baseline_changed = (saved["base"] != self.base or defaults != self.defaults)
            # A change in the Supervisor form supersedes an older UI override.
            for k, cfg in saved["devices"].items():
                if k in BASE_KEYS:
                    target = self.devices.get(k)
                    if target is None:
                        # Keep just the UI overrides for a reversible opt-out.
                        target = self.inactive[k] = dict(self.base[k])
                    for field in ("name","latency_ms"):
                        if saved["base"][k][field] == self.base[k][field]:
                            target[field] = cfg[field]
                else:
                    self.devices[k] = cfg
            for k in FLAGS:
                if defaults.get(k) == self.defaults[k] and k in saved.get("settings", {}):
                    self.settings[k] = saved["settings"][k]
        validate(self.devices)
        if any(type(x) is not bool for x in self.settings.values()):
            raise Problem("Ungültige Einstellungen.")

    def save(self, devices, flags):
        # Never copy administrative credentials or provider settings to the UI store.
        clean = {k:({f:d[f] for f in ("name","latency_ms")} if k in BASE_KEYS else d)
                 for k,d in devices.items()}
        clean.update(self.inactive)
        state = dict(revision=self.revision+1,devices=clean,settings=flags,
                     base=self.base,defaults=self.defaults)
        temp = self.path.with_suffix(".tmp")
        try:
            with temp.open("w",encoding="utf-8") as file:
                os.fchmod(file.fileno(),0o600)
                json.dump(state,file,ensure_ascii=False)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temp,self.path)
        finally:
            temp.unlink(missing_ok=True)
        self.revision += 1
        self.baseline_changed = False
        self.devices, self.settings = devices, flags

    def reconcile(self):
        # A Supervisor edit supersedes an override. Remember it exactly once,
        # otherwise returning to the earlier default can revive a stale offset.
        if self.baseline_changed:
            self.save(self.devices, self.settings)


class Panel:
    def __init__(self, runtime, store):
        self.runtime, self.store = runtime, store
        home = getattr(runtime, "home", None)
        self.network = getattr(home, "network", None)
        self.sendspin_entity = getattr(home, "sendspin_entity", SENDSPIN_ENTITY)
        self.cache, self.expires = [], 0.
        self.catalog_lock = asyncio.Lock()
        self.lock = asyncio.Lock()
        self.closing = False
        self._auditions = {}
        self.companion = getattr(runtime, "companion", None)

    async def catalog(self, force=False):
        async with self.catalog_lock:
            if force or time.monotonic() > self.expires:
                try:
                    async with ClientSession(timeout=ClientTimeout(total=4)) as session:
                        async with session.post("http://supervisor/core/api/template",
                                json={"template":CATALOG},allow_redirects=False,
                                headers={"Authorization":"Bearer "+self.runtime.home.token}) as resp:
                            resp.raise_for_status()
                            players = json.loads(await resp.text())
                            if isinstance(players,str):
                                players = json.loads(players)
                            self.cache = [dict(name=p["name"],entity=p["entity"]) for p in players
                                if re.fullmatch(r"media_player\.[a-z0-9_]+", p["entity"])]
                except Exception as exc:
                    self.expires = 0.
                    LOG.warning("Player discovery failed (%s)",type(exc).__name__)
                    raise Problem("Music Assistant ist gerade nicht erreichbar.",503) from None
                self.expires = time.monotonic()+15
        return self.cache

    async def status(self):
        try:
            players = await self.catalog()
            available = True
        except Problem:
            players, available = [], False
        used = {c["entity"] for c in self.store.devices.values()}
        used.add(self.sendspin_entity)
        spin = self.companion.status() if self.companion else None
        if spin:
            radio = self.runtime.rooms.get("radio")
            echo = self.runtime.rooms.get("echo")
            target = getattr(radio, "target", None)
            members = (getattr(target, "attrs", None) or {}).get("group_members")
            spin = dict(spin, paired=bool(spin.get("active") and echo and
                       isinstance(members, (list, tuple)) and len(members) == 2 and
                       echo.entity in members and self.sendspin_entity in members))
        return dict(**self.measurement_status(), settings=self.store.settings,
                    players=[p for p in players if p["entity"] not in used],
                    catalog_ready=available, busy=self.lock.locked(),
                    sendspin=spin, native=self.runtime.native.status()
                    if getattr(self.runtime, "native", None) else None)

    def measurement_status(self):
        # A player discovery request may take seconds. Never spend the short
        # acoustic comparison window waiting for an unrelated catalog refresh.
        devices = []
        for key,cfg in self.store.devices.items():
            item = dict(id=key, managed=key in BASE_KEYS, name=cfg["name"], entity=cfg["entity"],
                        latency_ms=cfg["latency_ms"],online=False, ready=False, active=False,
                        muted=False, probe_ms=0, instance=None, session=0, generation=0, measurable=False,
                        locked=False,clock_ready=False,error_ms=0,buffered_ms=0,
                        resyncs=0,trims=0,trimmed_ms=0,gaps=0,input_gaps=0,drops=0,adaptive=False)
            if room := self.runtime.rooms.get(key):
                item.update(room.snapshot())
                if key == "radio" and getattr(room, "direct", False):
                    item["output_entity"] = self.sendspin_entity
            devices.append(item)
        return dict(version=VERSION, revision=self.store.revision, devices=devices)

    def measurement_gate(self, key, data):
        """Only the browser that acquired a gate may transition or release it."""
        room = self.runtime.rooms.get(key)
        muted, probe = data.get("muted"), data.get("probe_ms", 0)
        revision, owner = data.get("revision"), data.get("owner")
        if (type(muted) is not bool or type(probe) is not int or (probe != 0 and probe not in PROBES)
                or (muted and probe) or type(revision) is not int or revision < 0
                or not isinstance(owner, str) or not re.fullmatch(r"[a-f0-9]{32}", owner)):
            raise Problem("Ungültiges Messsignal. Bitte die Bridge neu laden.")
        if (not room or data.get("instance") != room.instance
                or type(data.get("session")) is not int or data["session"] != room.session):
            raise Problem("AirPlay wurde neu verbunden. Bitte neu messen.",409)
        status = room.snapshot()  # also expires a lease if the timer is late
        if room.measurement_owner is not None and room.measurement_owner != owner:
            raise Problem("Eine weitere Messung läuft bereits.",409)
        if muted or probe:
            if status.get("latency_reset") or status.get("latency_ignored"):
                raise Problem("Empfänger hat den Zeitversatz verworfen. Bitte zuerst den Vorlauf verkleinern.",409)
            if self.lock.locked() or self.closing or revision != self.store.revision:
                raise Problem("Die Einstellungen ändern sich. Bitte neu messen.",409)
            if room.listen_owner is not None:
                raise Problem("Bitte zuerst den Hörvergleich beenden.",409)
            if muted and (status["muted"] or status["probe_ms"]):
                raise Problem("Eine weitere Messung läuft bereits.",409)
            if probe and (not status["muted"] or room.measurement_owner != owner):
                raise Problem("Das Vergleichsfenster ist abgelaufen. Bitte erneut messen.",409)
            if not status["measurable"]:
                raise Problem("Wiedergabe oder Audiodaten fehlen. Bitte prüfen, ob der Lautsprecher spielt.",409)
        # Release is idempotent after timeout and remains possible during a
        # concurrent edit of another device. No await can race this transition.
        room.set_probe(probe, owner=owner, muted=muted)
        LOG.info("Calibration %s session %d: silence=%s probe=%d ms confirmed=%s "
                 "clock=%s error=%.2f ms resyncs=%d trims=%d input_gaps=%d gaps=%d drops=%d",
                 key, room.session, muted, probe, room.rx.playing, status["clock_ready"],
                 status["error_ms"], status["resyncs"], status["trims"], status["input_gaps"],
                 status["gaps"], status["drops"])
        return dict(ok=True)

    @staticmethod
    def valid_listen_delta(room, base, delta):
        return (type(delta) is int and delta % 10 == 0 and -room.listen_reserve <= delta <= 500
                and -1900 <= base + delta <= 2000)

    def listen(self, key, data):
        """Preview an absolute offset from the stored value without committing it."""
        if (set(data) != {"id", "revision", "session", "instance", "owner", "delta_ms", "release"}
                or type(data["revision"]) is not int or data["revision"] < 0
                or type(data["session"]) is not int or type(data["release"]) is not bool
                or not isinstance(data["owner"], str) or not re.fullmatch(r"[a-f0-9]{32}", data["owner"])):
            raise Problem("Ungültige Eingabe für den Hörvergleich.")
        room = self.runtime.rooms.get(key)
        if (key not in self.store.devices or not room or data["instance"] != room.instance
                or data["session"] != room.session):
            raise Problem("AirPlay wurde neu verbunden. Bitte den Hörvergleich erneut öffnen.",409)
        status = room.snapshot()  # expire old leases before testing ownership
        owner, delta = data["owner"], data["delta_ms"]
        if room.listen_owner is not None and room.listen_owner != owner:
            raise Problem("Ein anderer Hörvergleich läuft bereits.",409)
        if data["release"]:
            # A paused stream or unrelated config change must never block
            # cleanup. Retain the last audition for explicit confirmation.
            if type(delta) is not int or delta != 0:
                raise Problem("Zum Beenden den Testversatz auf null setzen.")
            room.set_listen(0)
        else:
            if (self.lock.locked() or self.runtime.lock.locked() or self.closing or room.closing
                    or data["revision"] != self.store.revision):
                raise Problem("Die Einstellungen ändern sich. Bitte den Hörvergleich erneut öffnen.",409)
            if room.measurement_owner is not None or status["muted"] or status["probe_ms"]:
                raise Problem("Bitte zuerst die Mikrofonmessung beenden.",409)
            if status.get("latency_reset") or status.get("latency_ignored"):
                raise Problem("Der eingestellte Zeitversatz ist nicht aktiv. Bitte den Vorlauf verkleinern.",409)
            if not room.can_measure():
                raise Problem("Für den Hörvergleich zuerst AirPlay auf diesem Lautsprecher starten.",409)
            base = 0 if status.get("native_direct") else self.store.devices[key]["latency_ms"]
            if not self.valid_listen_delta(room, base, delta):
                raise Problem("Der Testversatz muss im verfügbaren Bereich und in 10-ms-Schritten liegen.")
            room.set_listen(delta, owner=owner)
            self._auditions[key] = (room.instance, self.store.revision, room.session, delta,
                                    time.monotonic() + AUDITION_TTL)
        return dict(ok=True, delta_ms=delta)

    def report(self, key, data):
        """Log an opt-in summary. Never persist a request or accept free text."""
        if (set(data) - {"mode"} != {"id", "instance", "revision", "session", "rounds", "result"}
                or ("mode" in data and data["mode"] not in ("music", "tone"))
                or data["result"] not in ("ok", "wide", "music", "failed", "interrupted")
                or not isinstance(data["rounds"], list) or len(data["rounds"]) > 4):
            raise Problem("Ungültiger Messbericht.")
        room = self.runtime.rooms.get(key)
        if (key not in self.store.devices or not room or data["instance"] != room.instance
                or type(data["revision"]) is not int or data["revision"] != self.store.revision
                or type(data["session"]) is not int or data["session"] != room.session):
            raise Problem("Der Messbericht gehört zu einer früheren Sitzung.",409)
        summaries = []
        for item in data["rounds"]:
            if (not isinstance(item, dict) or type(item.get("probe_ms")) is not int
                    or item["probe_ms"] not in PROBES or item.get("code") not in ROUND_CODES):
                raise Problem("Ungültiger Messdurchgang.")
            summary = f'{item["probe_ms"]}ms={item["code"]}'
            fields = set(item) - {"ref_db", "pair_db"}
            if item["code"] != "music":
                fields.discard("shift_ms")
            if item["code"] == "music":
                # The absolute lag still includes the temporary PCM delay.
                if (fields != {"probe_ms", "code", "lag_ms"}
                        or data["result"] not in ("music", "failed", "interrupted")
                        or item["probe_ms"] not in (450, 480, 420)
                        or type(item["lag_ms"]) is not int or not 80 <= item["lag_ms"] <= 900):
                    raise Problem("Ungültige Musikmessung.")
                summary += f'(lag_ms={item["lag_ms"]})'
            elif item["code"] in ("ok", "coarse"):
                if data["result"] == "music":
                    raise Problem("Ungültige Musikmessung.")
                low, high, min_pairs = 0, PROBES[item["probe_ms"]], 2
                if item["code"] == "coarse":
                    if high != 320 or data["result"] not in ("wide", "failed"):
                        raise Problem("Ungültige Grobmessung.")
                    low, high, min_pairs = 321, 1450, 3
                if (fields != {"probe_ms", "code", "ms", "pairs", "attempts"}
                        or any(type(item[k]) is not int for k in ("ms", "pairs", "attempts"))
                        or not low <= abs(item["ms"]) <= high
                        or not min_pairs <= item["pairs"] <= item["attempts"] <= 4):
                    raise Problem("Ungültige Messwerte.")
                summary += f'({item["ms"]:+d}ms,{item["pairs"]}/{item["attempts"]})'
            elif fields - {"peaks_ms"} != {"probe_ms", "code"}:
                raise Problem("Ungültiger Messdurchgang.")
            elif "peaks_ms" in item:
                peaks = item["peaks_ms"]
                if (not isinstance(peaks, list) or len(peaks) > 4
                        or any(type(p) is not int or not -500 <= p <= 820 for p in peaks)):
                    raise Problem("Ungültige Tonabstände.")
                summary += ",peaks_ms=[" + ",".join(map(str,peaks)) + "]"
            if "shift_ms" in item:
                shift = item["shift_ms"]
                if type(shift) is not int or abs(shift) > 150:
                    raise Problem("Ungültige Verschiebung.")
                summary += f',shift_ms={shift:+d}'
            if "ref_db" in item or "pair_db" in item:
                if any(type(item.get(k)) is not int or not -120 <= item[k] <= 0
                       for k in ("ref_db", "pair_db")):
                    raise Problem("Ungültige Messpegel.")
                summary += f',ref_db={item["ref_db"]},pair_db={item["pair_db"]}'
            summaries.append(summary)
        mode = f' mode={data["mode"]}' if "mode" in data else ""
        LOG.info("Calibration report %s session %d%s result=%s rounds=%s",
                 key, room.session, mode, data["result"], " ".join(summaries) or "-")
        return dict(ok=True)

    def check_adjustment(self, key, data):
        cfg = self.store.devices[key]
        room = self.runtime.rooms.get(key)
        previous, value = data.get("previous_ms"), data.get("latency_ms")
        audition = "audition" in data
        if audition:
            if (set(data) != {"id", "revision", "session", "instance", "entity", "previous_ms",
                              "latency_ms", "audition"}
                    or data["audition"] is not True or type(previous) is not int or type(value) is not int):
                raise Problem("Ungültiger Wert für den Hörvergleich.")
        elif (data["calibration"] is not True or "name" in data
              or type(previous) is not int or type(value) is not int or not 3 < abs(value - previous) <= 180):
            raise Problem("Ungültiger Messvorschlag. Bitte erneut messen.")
        # The panel lock serializes config writes. Also reject an in-progress
        # receiver replacement before commit can wait for the runtime lock.
        if (self.runtime.lock.locked() or not room or room.closing
                or type(data.get("session")) is not int or data["session"] != room.session
                or data.get("instance") != room.instance or data.get("entity") != cfg["entity"]
                or type(data.get("revision")) is not int or data["revision"] != self.store.revision
                or previous != cfg["latency_ms"]):
            if audition:
                raise Problem("Der Hörvergleich ist veraltet. Bitte erneut vergleichen.",409)
            raise Problem("Der Messvorschlag ist veraltet. Bitte erneut messen.",409)
        rx = getattr(room,"rx",None)
        if getattr(rx,"latency_reset",False) or getattr(rx,"latency_ignored",False):
            raise Problem("Empfänger hat den Zeitversatz verworfen. Bitte erneut einmessen.",409)
        if audition:
            delta = value - previous
            last = self._auditions.get(key)
            if (not self.valid_listen_delta(room, previous, delta) or not last
                    or last[:4] != (room.instance, self.store.revision, room.session, delta)
                    or time.monotonic() >= last[4]):
                raise Problem("Bitte diesen Zeitversatz erneut probehören.",409)
        if room.wanted or room.rx.active or room.state in ("playing", "buffering"):
            raise Problem("Bitte zuerst die Wiedergabe beenden.",409)

    async def sendspin_profile(self, data):
        c = self.companion
        disable = data["action"] == "disable"
        keys = {"action", "revision", "session", "seq"}
        if not disable:
            keys.update(("delay_ms", "direct"))
        if (set(data) != keys or not isinstance(data["session"], str) or not data["session"]
                or type(data["seq"]) is not int or data["seq"] < 0
                or (not disable and (type(data["direct"]) is not bool
                    or type(data["delay_ms"]) is not int or not 0 <= data["delay_ms"] <= 3000))):
            raise Problem("Ungültige Eingabe für den Sendspin-Dauerbetrieb.")
        async with self.runtime.lock:
            if (data["session"] != c.session or data["seq"] != c.seq
                    or (disable and not c.persistent)):
                raise Problem("Der Sendspin-Player hat sich geändert. Bitte neu laden.",409)
            radio = self.runtime.rooms.get("radio")
            switching = c.direct != (not disable and data["direct"])
            if switching and not disable:
                if (not radio or not radio.target or radio.target.grouped
                        or not await self.runtime.home.is_radio_player()):
                    raise Problem("Bitte den einzelnen Sendspin-Player in Music Assistant prüfen.",409)
            if switching and radio and (radio.closing or radio.wanted or radio.rx.active):
                raise Problem("Bitte zuerst AirPlay am DigitRadio beenden.",409)
            if switching and radio:
                radio.switching = True
            try:
                if disable:
                    await c.disable()
                else:
                    c.persist(data["session"],data["seq"],data["delay_ms"],direct=data["direct"])
            except ValueError as exc:
                raise Problem(str(exc),409) from None
            finally:
                if switching and radio:
                    radio.switching = False
                    radio.refresh_route()
            return dict(ok=True, sendspin=c.status())

    async def command(self, action, data):
        if not isinstance(data,dict):
            raise Problem("Eingabe nicht lesbar.")
        key = data.get("id","")
        if not isinstance(key,str):
            raise Problem("Ungültige Geräteauswahl.")
        native = getattr(self.runtime, "native", None)
        if action == "native":
            if not native or self.closing or self.lock.locked():
                raise Problem("Sendspin direkt gerade nicht verfügbar.",409)
            async with self.lock:
                result = await native.command(data)
                if data.get("action") != "prefer":
                    self._auditions.clear()
                return result
        if native and (native.busy or (native.active and action != "listen")):
            raise Problem("Bitte zuerst zu Music Assistant wechseln.",409)
        if action == "sendspin" and data.get("action") == "stop" and self.companion:
            if getattr(self.companion, "persistent", False):
                raise Problem("Der Dauerbetrieb ist aktiv. Bitte die Ansicht aktualisieren.",409)
            await self.companion.stop()
            return dict(ok=True)
        if action == "mute":
            return self.measurement_gate(key,data)
        if action == "listen":
            return self.listen(key,data)
        if action == "report":
            return self.report(key,data)
        if self.closing or self.lock.locked():
            raise Problem("Änderung läuft. Bitte kurz warten.",409)
        async with self.lock:
            st = self.store
            if data.get("revision",st.revision) != st.revision:
                raise Problem("Die Einstellungen wurden inzwischen geändert. Bitte neu laden.",409)
            if action == "sendspin":
                if (not self.companion or type(data.get("revision")) is not int
                        or data.get("action") not in ("start", "tune", "persist", "disable")):
                    raise Problem("Sendspin-Test nicht verfügbar. Bitte neu laden.",409)
                if data["action"] in ("persist", "disable"):
                    return await self.sendspin_profile(data)
                if data["action"] == "tune":
                    if (set(data) != {"action", "revision", "session", "seq", "delay_ms"}
                            or not isinstance(data["session"], str) or not data["session"]
                            or type(data["seq"]) is not int or data["seq"] < 0
                            or type(data["delay_ms"]) is not int or not 0 <= data["delay_ms"] <= 3000):
                        raise Problem("Ungültige Eingabe für den Sendspin-Abgleich.")
                    try:
                        self.companion.tune(data["session"], data["seq"], data["delay_ms"])
                    except ValueError as exc:
                        raise Problem(str(exc),409) from None
                    return dict(ok=True, sendspin=self.companion.status())
                try:
                    self.companion.start(data.get("codec"), data.get("delay_ms"))
                except ValueError as exc:
                    raise Problem(str(exc),409) from None
                return dict(ok=True)
            if self.companion and self.companion.active and (key in BASE_KEYS or action == "settings"):
                if not getattr(self.companion, "persistent", False):
                    raise Problem("Bitte zuerst den Sendspin-Test beenden.",409)
                if (key == "radio" or action == "settings") and self.companion.stream_owned:
                    raise Problem("Bitte zuerst die Radiowiedergabe beenden.",409)
            devices, flags = deepcopy(st.devices), dict(st.settings)
            if action in ("delete","update") and key not in devices:
                raise Problem("Gerät nicht mehr vorhanden.",409)
            if action == "add":
                entity = data.get("entity")
                if entity == self.sendspin_entity:
                    raise Problem("Dieser Player gehört zum DigitRadio.",409)
                choices = await self.catalog(force=True)
                if not any(item["entity"] == entity for item in choices):
                    raise Problem("Der gewählte Player ist nicht in Music Assistant verfügbar.",409)
                used = {v.get("port") for v in devices.values()}
                port = next((p for p in range(17600,17700) if p not in used and
                             self.runtime.free_port(p)), None)
                if port is None:
                    raise Problem("Kein AirPlay-Port frei.",409)
                key = "zone_"+secrets.token_hex(6)
                devices[key] = dict(entity=entity,name=data.get("name"),
                                    latency_ms=data.get("latency_ms",0),port=port)
            elif action == "delete":
                if key in BASE_KEYS:
                    raise Problem("Die vorhandenen Anschlüsse sind geschützt.",409)
                del devices[key]
            elif action == "update":
                if "calibration" in data or "audition" in data:
                    self.check_adjustment(key,data)
                for field in ("name","latency_ms"):
                    if field in data:
                        devices[key][field] = data[field]
            elif action == "settings":
                for k in FLAGS:
                    if k in data:
                        if type(data[k]) is not bool:
                            raise Problem("Ungültige Einstellung.")
                        flags[k] = data[k]
            else:
                raise Problem("Unbekannte Aktion.",404)
            validate(devices)
            if (devices,flags) != (st.devices,st.settings):
                await self.runtime.commit(st,devices,flags)
                self._auditions.clear()  # every prior audition used an older revision
            return dict(ok=True,revision=st.revision)

    def app(self):
        @web.middleware
        async def gate(request,handler):
            if not self.network or request.remote != self.network.peer:
                raise web.HTTPForbidden()
            if request.method == "POST" and (request.headers.get("X-Bridge") != "1"
                    or request.content_type != "application/json"):
                raise web.HTTPForbidden()
            try:
                resp = await handler(request)
            except Problem as exc:
                resp = web.json_response({"error":str(exc)},status=exc.status)
            except (UnicodeError,json.JSONDecodeError):
                resp = web.json_response({"error":"Ungültige Eingabe."},status=400)
            except web.HTTPException:
                raise
            except Exception as exc:
                LOG.error("Bridge request failed (%s)",type(exc).__name__)
                resp = web.json_response({"error":"Aktion fehlgeschlagen. Bitte erneut prüfen."},status=503)
            resp.headers.update({"Cache-Control":"no-store", "X-Content-Type-Options":"nosniff",
                "Referrer-Policy":"no-referrer","Permissions-Policy":"microphone=(self)",
                "Content-Security-Policy":"default-src 'self'; connect-src 'self'; media-src 'self' blob:; "
                "img-src 'self' data:; object-src 'none'; base-uri 'none'; frame-ancestors 'self'; "
                "form-action 'none'; worker-src 'self' blob:"})
            return resp

        async def assets(req):
            name = req.match_info.get("name","index.html")
            if name not in ASSETS:
                raise web.HTTPNotFound()
            return web.Response(body=(BASE/name).read_bytes(),content_type=ASSETS[name],charset="utf-8")

        async def status(req):
            return web.json_response(await self.status())

        async def measurement_status(req):
            return web.json_response(self.measurement_status())

        async def command(req):
            result = await self.command(req.match_info["action"], await req.json())
            return web.json_response(result)

        app = web.Application(middlewares=[gate],client_max_size=4096)
        app.router.add_get("/",assets)
        app.router.add_get("/{name}",assets)
        app.router.add_get("/api/status",status)
        app.router.add_get("/api/measurement_status",measurement_status)
        app.router.add_post("/api/{action}",command)
        return app

    async def start(self):
        if not self.network:
            raise OSError("Home Assistant bridge unavailable")
        self.runner = web.AppRunner(self.app(),access_log=None,shutdown_timeout=8)
        await self.runner.setup()
        try:
            await web.TCPSite(self.runner,self.network.host,18749).start()
        except BaseException:
            await self.runner.cleanup()
            raise
        LOG.info("AirPlay Bridge %s UI ready via HA Ingress", VERSION)

    async def close(self):
        self.closing = True
        await self.runner.cleanup()
