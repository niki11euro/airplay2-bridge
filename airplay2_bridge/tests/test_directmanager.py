"""Full loopback trial and rollback, no mDNS, speakers or HA credentials."""
from directnetwork import LOOPBACK, PRIVATE_LANS
import asyncio
from types import SimpleNamespace
from unittest.mock import patch, AsyncMock, Mock
import unittest
from pathlib import Path
import tempfile
from aiohttp import web
from aiohttp.test_utils import TestServer
from aiosendspin.noise import (Identity, InMemoryClientPairingStore, PairingPsk,
                               PSKPairingToken, encode_psk_token, generate_psk, psk_id_for)
from bridge import Runtime
from controls import Home, SENDSPIN_ENTITY
from directmanager import DirectManager
from experimental import test_dlna_control as dlna
from experimental.relay import player
from experimental.companion import renderer_id
from panel import Problem, Panel


class TestManager(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        radio = f"media_player.digitradio580_{bytes(range(6)).hex()}"
        self.device = Identity.generate()
        self.client_store = InMemoryClientPairingStore()
        psk = generate_psk()
        await self.client_store.set_pairing_psk(PairingPsk(psk_id_for(psk),psk))
        token = encode_psk_token(PSKPairingToken(self.device.peer_id,psk))
        self.echo = player(self.device,self.client_store,delay_ms=0)
        self.addAsyncCleanup(self.echo.disconnect)
        async def handler(req):
            ws = web.WebSocketResponse()
            await ws.prepare(req)
            await self.echo.attach_websocket(ws)
            return ws
        app = web.Application()
        app.router.add_get("/sendspin",handler)
        local = await self.enterAsyncContext(TestServer(app,host=LOOPBACK))
        self.radio = dlna.TestDlnaControl()
        await self.radio.asyncSetUp()
        self.addAsyncCleanup(self.radio.server.close)
        self.radio.udn = f"<UDN>{renderer_id(radio)}</UDN>"
        self.enterContext(patch("directradio.discover",return_value=self.radio.url))
        self.enterContext(patch("aiosendspin.server.server.AsyncZeroconf",side_effect=AssertionError))
        self.enterContext(patch("bridge.Receiver.start",new_callable=AsyncMock))
        self.vban = self.enterContext(patch("bridge.Output",side_effect=lambda *a:Mock(gaps=0,drops=0,last=None)))
        home = Home("fixture")
        home.states = {key:dict(s="idle",a={"volume_level":.2}) for key in
                       ("media_player.echo", radio, SENDSPIN_ENTITY)}
        self.runtime = rt = Runtime(home,SimpleNamespace(withdraw=AsyncMock()),None,blockaudio=True)
        rt.visible = lambda room: True
        rt.companion = Mock(persistent=True,direct=True,codec="l16",base_ms=400,relay=None,
                            delay_ms=400,renderer_entity=radio,stop=AsyncMock())
        from dataclasses import asdict
        from experimental.relay import Stats
        rt.companion.status.return_value = dict(saved_ms=400,synced=True,delay_ms=400,applied_ms=400,
                                             codec='l16',saved_codec='l16',seq=0,stats=asdict(Stats()))
        store = SimpleNamespace(devices={
            "echo":dict(name="Echo",entity="media_player.echo",provider="vban_receiver--foo",latency_ms=35),
            "radio":dict(name="Radio",entity=radio,provider="vban_receiver--bar",latency_ms=-265)},
            settings=dict(buffer_correction=True,adaptive_timing=True,buffer_diagnostics=False),revision=26)
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))/"direct"
        self.m = rt.native = DirectManager(rt,store,LOOPBACK,folder)
        self.panel = Panel(rt,store)
        self.m._url = AsyncMock(return_value=str(local.make_url("/sendspin").with_scheme("ws")))
        self.auth = self.enterContext(patch("directecho._home_token",return_value=token))
        self.addAsyncCleanup(self.end)
        for k,cfg in store.devices.items():
            await rt.open_room(k,cfg,store.settings)
        await self.cmd("bind",service="my-echo",client_id=self.device.peer_id)

    async def end(self):
        await self.m.shutdown()
        for k in list(self.runtime.rooms):
            await self.runtime.close_room(k)

    async def cmd(self, action, **data):
        await self.panel.command("native",dict(revision=26,action=action,**data))
        if self.m.job:
            await self.m.job

    async def test_switch_and_restore(self):
        await self.cmd("start")
        self.assertTrue(self.m.active,self.m.error)
        self.assertTrue(self.m.status()["authenticated"])
        self.assertEqual(self.vban.call_count,2)
        self.assertEqual([d['latency_ms'] for d in self.panel.measurement_status()["devices"]],[0,0])
        with self.assertRaises(Problem):
            await self.panel.command("update",dict(id="echo",revision=26,latency_ms=123))
        self.m.deadline = 0
        self.runtime.rooms['echo'].wanted = True
        await self.m.expire()
        self.assertTrue(self.m.active)
        self.runtime.rooms['echo'].wanted = False
        await self.m.expire()
        await self.m.job
        self.assertFalse(self.m.active)
        self.assertEqual(self.vban.call_count,4)
        self.assertEqual([d['latency_ms'] for d in self.panel.measurement_status()["devices"]],[35,-265])
        self.assertEqual(self.panel.store.revision,26)
        self.runtime.companion.resume.assert_called_once()
        self.assertNotIn("Play",self.radio.actions)

    async def test_failed_auth_rolls_back(self):
        self.auth.return_value = None
        await self.cmd("start")
        self.assertFalse(self.m.active)
        self.assertTrue(self.m.needs_pairing)
        self.assertEqual(set(self.runtime.rooms),{"echo","radio"})
        self.assertIsNone(self.m.server)
        self.runtime.companion.resume.assert_called_once()

    async def test_active_stream_does_not_switch(self):
        self.runtime.rooms["radio"].wanted=True
        with self.assertRaises(Problem):
            await self.cmd("start")
        self.runtime.companion.stop.assert_not_awaited()
        self.auth.assert_not_awaited()

    async def test_registry_discovery_and_ambiguous_names(self):
        import json
        self.runtime.adv._zc = Mock()
        async def route(rows):
            from unittest.mock import MagicMock
            ctx = MagicMock()
            ctx.return_value.__aenter__.return_value = MagicMock()
            res = ctx.return_value.__aenter__.return_value.post.return_value.__aenter__.return_value
            res.status=200
            res.text=AsyncMock(return_value=json.dumps(rows))
            with patch('directmanager.ClientSession',ctx):
                return await self.m._registry_url()
        self.assertEqual(await route([f'http://{PRIVATE_LANS[-1][11]}:28931']), f'ws://{PRIVATE_LANS[-1][11]}:28928/sendspin')
        for rows in ([],[f'http://{PRIVATE_LANS[-1][11]}:28931']*2,[f'http://{PRIVATE_LANS[-1][11]}:443'],[f'http://{LOOPBACK}:28931']):
            with self.assertRaises((Problem,RuntimeError)):
                await route(rows)

    async def restart(self):
        old = self.m
        await old.shutdown()
        self.assertFalse(self.runtime.rooms)
        self.m = self.runtime.native = DirectManager(self.runtime,old.store,old.ip,old.folder)
        self.m._url = AsyncMock(return_value=old._url.return_value)
        self.runtime.home.ready.set()

    async def test_prefer_persist_and_disable(self):
        with self.assertRaises(Problem):
            await self.cmd("prefer")
        await self.cmd("start")
        self.assertTrue(self.m.active)
        self.assertFalse(self.m.preferred)
        first = self.runtime.rooms["echo"]
        first.wanted = True
        await self.cmd("prefer")
        self.assertIs(first,self.runtime.rooms["echo"])
        self.assertTrue(first.wanted)
        first.wanted = False
        self.assertEqual(self.m.default.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.m.status()["remaining_s"],0)
        self.assertEqual(self.m.status()["ma_offsets"],{"echo":35,"radio":-265})
        self.assertTrue(self.m.status()["preferred"])
        await self.m.expire()
        self.assertTrue(self.m.active)
        await self.restart()
        self.assertTrue(self.m.preferred)
        self.auth.reset_mock()
        await self.m.bootstrap()
        self.assertTrue(self.m.active,self.m.error)
        self.assertTrue(self.m.status()["authenticated"])
        self.assertTrue(self.m.status()["dlna"]["synced"])
        self.assertEqual(self.m.status()["dlna"]["delay_ms"],400)
        self.assertEqual(self.vban.call_count,2)
        self.auth.assert_not_awaited()
        self.assertNotIn("Play",self.radio.actions)
        self.assertEqual([d['latency_ms'] for d in self.panel.measurement_status()["devices"]],[0,0])
        self.assertEqual(self.m.deadline,0.)
        await self.cmd("stop")
        self.assertFalse(self.m.default.exists())
        self.assertFalse(self.m.preferred)
        self.assertFalse(self.m.active)
        self.assertFalse(DirectManager(self.runtime,self.m.store,self.m.ip,self.m.folder).preferred)
        self.assertEqual([d['latency_ms'] for d in self.panel.measurement_status()["devices"]],[35,-265])

    async def test_automatic_waits_for_free_players(self):
        await self.cmd("start")
        await self.cmd("prefer")
        await self.restart()
        home = self.runtime.home
        entity = self.m.entities()[0]
        for state in ("playing","paused","buffering","unknown","unavailable"):
            home.states[entity]["s"] = state
            await self.m.bootstrap()
            self.assertFalse(self.m.active)
        home.states[entity]["s"] = "idle"
        home.states[entity]["a"]["group_members"] = [entity,"media_player.other"]
        await self.m.bootstrap()
        self.assertFalse(self.m.active)
        self.m._url.assert_not_awaited()
        for k,cfg in self.m.store.devices.items():
            await self.runtime.open_room(k,cfg,self.m.store.settings)
        home.change({"a":{entity:dict(s="idle",a={})}})
        home.ready.clear()
        await self.m.expire()
        self.assertFalse(self.m.busy)
        home.ready.set()
        self.runtime.rooms["radio"].wanted=True
        await self.m.expire()
        self.assertFalse(self.m.busy)
        self.runtime.rooms["radio"].wanted=False
        c = self.runtime.companion
        c.relay=SimpleNamespace(playing=True,current=None,jobs=set())
        await self.m.expire()
        self.assertFalse(self.m.busy)
        c.relay=None
        home.change({"a":{SENDSPIN_ENTITY:dict(s="unavailable",a={})}})
        await self.m.expire()
        self.assertTrue(self.m.busy)
        await self.m.job
        self.assertTrue(self.m.active,self.m.error)
        self.assertTrue(self.m.preferred)
        self.assertEqual(self.m.deadline,0.)
        self.assertNotIn("Play",self.radio.actions)

    async def test_automatic_does_not_pair_and_can_disable_in_fallback(self):
        await self.cmd("start")
        await self.cmd("prefer")
        await self.restart()
        self.auth.reset_mock()
        (self.m.folder/"pairings.json").unlink()
        await self.m.bootstrap()
        self.assertTrue(self.m.preferred)
        self.assertFalse(self.m.active)
        self.assertTrue(self.m.needs_pairing)
        self.assertIsNone(self.m.server)
        self.auth.assert_not_awaited()
        self.assertNotIn("Play",self.radio.actions)
        await self.cmd("stop")
        self.assertFalse(self.m.preferred)
        self.assertFalse(self.m.default.exists())

    async def test_default_is_bound_to_physical_devices_and_profile(self):
        await self.cmd("start")
        await self.cmd("prefer")
        await self.restart()
        m = self.m
        self.assertTrue(m.preferred)
        def loaded():
            return DirectManager(self.runtime,m.store,m.ip,m.folder).preferred
        self.runtime.companion.base_ms = self.runtime.companion.delay_ms = 480
        self.assertFalse(loaded())
        self.runtime.companion.base_ms = self.runtime.companion.delay_ms = 400
        m.store.devices['echo']['entity'] = 'media_player.other'
        self.assertFalse(loaded())
        m.store.devices['echo']['entity'] = 'media_player.echo'
        self.assertTrue(loaded())
        m.default.chmod(0o644)
        self.assertFalse(loaded())
        m.default.chmod(0o600)
        m.default.write_text('{"version":true}')
        self.assertFalse(loaded())
        m.default.write_text('{invalid')
        self.assertFalse(loaded())

    async def test_automatic_failed_discovery_backs_off(self):
        await self.cmd("start")
        await self.cmd("prefer")
        await self.restart()
        self.m._url.side_effect = TimeoutError()
        await self.m.bootstrap()
        self.assertFalse(self.m.active)
        self.assertTrue(self.m.preferred)
        self.assertFalse(self.m.busy)
        self.assertNotIn("Play",self.radio.actions)
        for k,cfg in self.m.store.devices.items():
            await self.runtime.open_room(k,cfg,self.m.store.settings)
        await self.m.expire()
        self.assertFalse(self.m.busy)
        self.m._url.assert_awaited_once()
