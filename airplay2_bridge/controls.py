"""Small Home Assistant WebSocket client. No on-disk credentials or status polling."""
import asyncio
import json
import logging
import re
from aiohttp import ClientSession, ClientTimeout
from websockets.asyncio.client import connect
from experimental import RADIO_LABEL

LOG = logging.getLogger("controls")
URL = "ws://supervisor/core/websocket"
# The legacy default is the slug of the virtual player's public display name.
SENDSPIN_ENTITY = "media_player." + re.sub(r"[^a-z0-9]+", "_", RADIO_LABEL.lower())
RADIO_CHECK = ("{% set e = '__entity__' %}"
               "{{ e in integration_entities('music_assistant') and "
               "device_attr(e, 'model') == 'AirPlay Bridge DLNA' and "
               "state_attr(e, 'mass_player_type') == 'player' and "
               "state_attr(e, 'supported_features')|int(0)|bitwise_and(512) != 0 }}")


class Home:
    def __init__(self, token, *, sendspin_entity=SENDSPIN_ENTITY, network=None):
        if not re.fullmatch(r"media_player\.[a-z0-9_]+", sendspin_entity):
            raise ValueError("Invalid virtual player entity")
        self.sendspin_entity = sendspin_entity
        self.network = network
        self.token = token
        self.rooms = {}
        self.states = {}
        self.ready = asyncio.Event()
        self.ws = None
        self.pending = {}
        self.number = 1
        self.watching = set()
        self.subscriptions = {}

    async def is_radio_player(self):
        """Check the MA renderer before routing. Never pick an entity by its display name."""
        try:
            async with ClientSession(timeout=ClientTimeout(total=3)) as session:
                async with session.post("http://supervisor/core/api/template",
                        json={"template": RADIO_CHECK.replace("__entity__", self.sendspin_entity)}, allow_redirects=False,
                        headers={"Authorization": "Bearer " + self.token}) as resp:
                    return resp.status == 200 and (await resp.text()).strip().lower() == "true"
        except Exception as exc:
            LOG.warning("Sendspin entity check unavailable (%s)", type(exc).__name__)
            return False

    async def watch(self, entity):
        """Add a player without reconnecting the other live subscriptions."""
        if not self.ws or entity not in self.rooms or entity in self.watching:
            return
        self.number += 1
        key = self.number
        self.watching.add(entity)
        self.subscriptions[key] = entity
        try:
            await self.ws.send(json.dumps(dict(id=key, type="subscribe_entities",
                                               entity_ids=[entity])))
        except Exception as exc:
            self.watching.discard(entity)
            self.subscriptions.pop(key,None)
            raise ConnectionError from exc

    async def unwatch(self, entity):
        key = next((k for k, v in self.subscriptions.items() if v == entity),None)
        if key is None:
            return
        self.subscriptions.pop(key,None)
        self.watching.discard(entity)
        self.states.pop(entity,None)
        if self.ws:
            self.number += 1
            try:
                await self.ws.send(json.dumps(dict(id=self.number, type="unsubscribe_events",
                                                    subscription=key)))
            except Exception:
                LOG.warning("Player subscription will expire on reconnect")


    def change(self, event):
        for entity in event.get("r", []):
            self.states.pop(entity, None)
        for entity, state in event.get("a", {}).items():
            self.states[entity] = state
        for entity, delta in event.get("c", {}).items():
            state = self.states.setdefault(entity, {})
            more, less = delta.get("+", {}), delta.get("-", {})
            if "s" in more:
                state["s"] = more["s"]
            attrs = state.setdefault("a", {})
            attrs.update(more.get("a", {}))
            for key in less.get("a", []):
                attrs.pop(key, None)
        for entity, room in self.rooms.items():
            state = self.states.get(entity, {})
            room.state_change(state.get("s", "unavailable"), state.get("a", {}))

    async def run(self, initial=()):
        delay = 1
        while True:
            try:
                async with connect(URL, proxy=None, open_timeout=10, close_timeout=3,
                                   ping_interval=25, ping_timeout=15) as ws:
                    async with asyncio.timeout(12):
                        if json.loads(await ws.recv())["type"] != "auth_required":
                            raise ConnectionError
                        await ws.send(json.dumps(dict(type="auth", access_token=self.token)))
                        if json.loads(await ws.recv())["type"] != "auth_ok":
                            raise PermissionError
                        self.watching = {k for k,v in self.rooms.items() if not v.local}
                        if not self.watching:
                            self.watching = set(self.rooms)
                        if not self.watching:
                            # Subscribe before the first AirPlay announcement when
                            # the preferred route needs a fresh idle check.
                            self.watching = set(initial)
                        if not self.watching:
                            raise ConnectionError
                        await ws.send(json.dumps(dict(id=1, type="subscribe_entities",
                                                     entity_ids=list(self.watching))))
                        if not json.loads(await ws.recv()).get("success"):
                            raise RuntimeError("Subscription rejected")
                        first = json.loads(await ws.recv())
                        self.ws = ws
                        self.change(first["event"])
                        for entity in list(self.rooms):
                            await self.watch(entity)
                        self.ready.set()
                        LOG.info("Home Assistant connected, %d/%d players registered",
                                 len(self.states), len(self.rooms))
                        delay = 1
                    async for raw in ws:
                        msg = json.loads(raw)
                        if msg.get("type") == "event":
                            if msg.get("id") == 1 or msg.get("id") in self.subscriptions:
                                self.change(msg["event"])
                        elif msg.get("type") == "result":
                            if msg["id"] in self.subscriptions and not msg.get("success"):
                                self.watching.discard(self.subscriptions.pop(msg["id"]))
                                LOG.warning("Player subscription rejected, scheduling retry")
                            fut = self.pending.get(msg["id"])
                            if fut and not fut.done():
                                fut.set_result(msg.get("success", False))
            except Exception as exc:
                LOG.warning("Home Assistant reconnecting (%s)", type(exc).__name__)
            finally:
                self.ws = None
                self.ready.clear()
                self.states.clear()
                self.watching.clear()
                self.subscriptions.clear()
                for fut in self.pending.values():
                    if not fut.done():
                        fut.set_result(False)
                for room in self.rooms.values():
                    room.state_change("unavailable", {})
            await asyncio.sleep(delay)
            delay = min(delay * 2, 20)

    async def call(self, entity, service, **data):
        if entity not in self.rooms or service not in ("play_media", "media_stop", "volume_set"):
            raise ValueError("Invalid media control")
        if not self.ws:
            return False
        self.number += 1
        key = self.number
        fut = self.pending[key] = asyncio.get_running_loop().create_future()
        try:
            async with asyncio.timeout(12):
                await self.ws.send(json.dumps(dict(id=key, type="call_service",
                    domain="media_player", service=service, service_data=dict(entity_id=entity, **data))))
                if await fut:
                    return True
        except Exception as exc:
            LOG.warning("HA call %s interrupted (%s)", service, type(exc).__name__)
        finally:
            self.pending.pop(key, None)
        LOG.warning("HA did not confirm %s", service)
        return False
