"""Loopback Sendspin + UPnP. No mDNS, SSDP, HA, hardware or persisted state."""
from directnetwork import LOOPBACK, PRIVATE_LANS
import asyncio
import json
import unittest
from unittest.mock import patch

from aiohttp import ClientSession

from directradio import DirectRadio
from experimental import test_dlna_control as dlna
from experimental.companion import renderer_id
from experimental.dlna_control import DlnaBusy, DlnaError
from experimental.fake_source import Source
from experimental.relay import CONTENT


LOCAL = LOOPBACK
ENTITY = f"media_player.digitradio580_{bytes(range(6)).hex()}"
UDN = renderer_id(ENTITY)


class DirectRadioTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(patch("aiosendspin.server.server.AsyncZeroconf",
                                side_effect=AssertionError("unexpected mDNS")))
        self.radio = dlna.TestDlnaControl()
        await self.radio.asyncSetUp()
        self.addAsyncCleanup(self.radio.server.close)
        self.radio.udn = f"<UDN>{UDN}</UDN>"
        self.radio.rel_time = "00:00:01"
        self.discover = self.enterContext(patch("directradio.discover", return_value=self.radio.url))
        self.source = await self.enterAsyncContext(Source())

    def make(self, **kw):
        radio = DirectRadio(LOCAL, renderer_entity=ENTITY, **kw)
        self.addAsyncCleanup(radio.close)
        return radio

    async def test_only_ephemeral_identity_and_loopback_server(self):
        with patch("directradio.Path.read_text", return_value=json.dumps({"radio":{"entity":ENTITY}})):
            r = DirectRadio(LOCAL)
        self.addAsyncCleanup(r.close)
        self.assertNotEqual(r.client_id, self.make().client_id)
        self.assertEqual(r.client_id, r.client.identity.peer_id)
        for bad in ("ws://localhost:8123/sendspin", f"ws://{PRIVATE_LANS[0][1]}:8123/sendspin",
                    f"ws://{LOOPBACK}:9000/sendspin?x", f"ws://{LOOPBACK}:65536/sendspin",
                    f"ws://{LOOPBACK}@other:8123/sendspin", f"ws://{LOOPBACK}:80/"):
            with self.assertRaises(ValueError):
                await r.start(bad)
        self.discover.assert_not_awaited()
        for kw in (dict(delay_ms=True), dict(delay_ms=-1), dict(delay_ms=3001), dict(codec="pcm")):
            with self.assertRaises(ValueError):
                self.make(**kw)
        self.assertFalse(r.stats()["connected"])
        self.assertEqual(self.radio.actions, [])

    async def test_renderer_identity_and_idle_before_connect(self):
        for key, value, error in (("udn", "<UDN>uuid:wrong</UDN>", DlnaError),
                                  ("model", "<modelName>Other</modelName>", DlnaError),
                                  ("state", "PLAYING", DlnaBusy)):
            with patch.object(self.radio, key, value):
                r = self.make()
                with self.assertRaises(error):
                    await r.start(self.source.url)
                self.assertIsNone(r.relay)
                self.assertFalse(r.client.connected)
        self.assertEqual(self.radio.actions, ["GetTransportInfo"])
        self.assertFalse(self.source._server.connected_clients)

    async def test_cancel_during_connect_closes_http_and_upnp(self):
        r = self.make()
        entered = asyncio.Event()
        async def hold(_url):
            entered.set()
            await asyncio.Event().wait()
        with patch.object(r.client, "connect", side_effect=hold):
            async with asyncio.timeout(3):
                task = asyncio.create_task(r.start(self.source.url))
                await entered.wait()
                relay = r.relay
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                self.assertFalse(relay.server.is_serving())
                self.assertIsNone(relay.device._client)
                self.assertIsNone(r.relay)
        self.assertEqual(self.radio.actions, ["GetTransportInfo"])

    async def connect(self, codec):
        r = self.make(codec=codec)
        server = self.source._server
        await server.approve_unpaired(r.client_id)
        await r.start(self.source.url)
        self.discover.assert_awaited_once_with(LOCAL, UDN)
        self.assertEqual(self.radio.actions, ["GetTransportInfo"])
        self.assertEqual(r.stats()["delay_ms"], 0)
        self.assertEqual(r.stats()["codec"], codec)
        self.assertTrue(r.stats()["connected"])
        self.assertEqual([p.client_id for p in server.connected_clients], [r.client_id])
        with self.assertRaises(RuntimeError):
            await r.start(self.source.url)
        return r

    async def exercise(self, codec, takeover):
        r = await self.connect(codec)
        # Source normally approves newly discovered players. Here the only
        # authorized player must be the one approved before its connection.
        pcm = bytes(19200 * 4)
        with patch.object(self.source._server, "approve_unpaired") as approve:
            async with asyncio.timeout(8), ClientSession() as http, asyncio.TaskGroup() as jobs:
                jobs.create_task(self.source.play(pcm))
                while self.radio.state != "PLAYING":
                    await asyncio.sleep(.005)
                async with http.get(self.radio.media) as response:
                    self.assertEqual(response.headers["Content-Type"], CONTENT[codec])
                    first = await response.content.readexactly(960)
                    status = r.stats()
                    self.assertTrue(status["synced"] and status["stream_owned"])
                    self.assertNotIn(self.radio.media, json.dumps(status, allow_nan=False))
                    if takeover:
                        self.radio.track = self.radio.media = "other"
                    rest = await response.read()
            approve.assert_awaited_once_with(r.client_id)
        self.assertEqual(self.radio.actions.count("Play"), 1)
        self.assertEqual(self.radio.actions.count("Stop"), 0 if takeover else 1)
        self.assertEqual(self.radio.state, "PLAYING" if takeover else "STOPPED")
        self.assertFalse(any("Volume" in action for action in self.radio.actions))
        self.assertFalse(r.stats()["stream_owned"])
        self.assertGreater(r.stats()["sent"], 0)
        self.assertEqual(r.stats()["errors"], 0)
        await asyncio.gather(r.close(), r.close())
        self.assertFalse(r.stats()["connected"])
        self.assertEqual(r.stats()["started"], 1)
        return first + rest

    async def test_sendspin_l16_and_owned_stop(self):
        self.assertEqual(await self.exercise("l16", False), bytes(19200 * 4))

    async def test_sendspin_mp3_and_foreign_uri(self):
        data = await self.exercise("mp3", True)
        self.assertEqual(data[:3], b"\xff\xfb\xe4")
        self.assertEqual(len(data) % 960, 0)

    async def test_close_while_receiving_only_stops_own_transport(self):
        r = await self.connect("l16")
        relay = r.relay
        async with asyncio.timeout(8), ClientSession() as http, asyncio.TaskGroup() as jobs:
            jobs.create_task(self.source.play(bytes(19200 * 4)))
            while self.radio.state != "PLAYING":
                await asyncio.sleep(.005)
            async with http.get(self.radio.media) as response:
                await response.content.readexactly(960)
                self.assertTrue(r.stats()["stream_owned"])
                await r.close()
                self.assertFalse(relay.server.is_serving())
                self.assertFalse(r.stats()["connected"])
                self.assertFalse(r.stats()["stream_owned"])
                self.assertEqual(self.radio.actions.count("Stop"), 1)
                self.assertEqual(self.radio.state, "STOPPED")
