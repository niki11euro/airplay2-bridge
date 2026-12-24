"""Pair a real SDK client on loopback. Home Assistant is simulated locally."""
from directnetwork import LOOPBACK, SSDP_GROUP

NON_LAN = SSDP_GROUP  # multicast must never be treated as a LAN renderer

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestServer
from aiosendspin.noise import (FileServerPairingStore, Identity, InMemoryClientPairingStore,
                               PairingPsk, PSKPairingToken, encode_psk_token, generate_psk, psk_id_for)
from aiosendspin.server import SendspinServer

from directecho import PairRequired, connect_echo
from experimental.relay import player


class EchoTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(patch("aiosendspin.server.server.AsyncZeroconf",
                                side_effect=AssertionError("mDNS")))
        self.enterContext(patch("directecho._TIMEOUT", 2))
        self.home = SimpleNamespace(token="dummy-auth")
        self.device = Identity.generate()
        self.cid = self.device.peer_id
        self.sid = Identity.generate()
        self.path = Path(self.enterContext(TemporaryDirectory())) / "store.json"
        store = InMemoryClientPairingStore()
        psk = generate_psk()
        await store.set_pairing_psk(PairingPsk(psk_id_for(psk), psk))
        self.token = encode_psk_token(PSKPairingToken(self.cid, psk))
        self.echo = player(self.device, store, delay_ms=0)
        self.addAsyncCleanup(self.echo.disconnect)
        self.auths = self.dials = 0
        app = web.Application()
        app.router.add_get("/sendspin", self.attach)
        app.router.add_get("/core/websocket", self.auth)
        self.peer = await self.enterAsyncContext(TestServer(app, host=LOOPBACK))
        self.url = str(self.peer.make_url("/sendspin").with_scheme("ws"))
        local = str(self.peer.make_url("/core/websocket").with_scheme("ws"))
        self.enterContext(patch("directecho._HA_URL", local))
        self.server = await self.new_server()

    async def new_server(self):
        server = SendspinServer(asyncio.get_running_loop(), self.sid, "Loopback",
                               pairing_store=await FileServerPairingStore.open(self.path))
        self.addAsyncCleanup(server.close)
        return server

    async def attach(self, request):
        self.dials += 1
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await self.echo.attach_websocket(ws)
        return ws

    async def auth(self, request):
        self.auths += 1
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await ws.send_json(dict(type="auth_required"))
        self.assertEqual(await ws.receive_json(), dict(type="auth", access_token=self.home.token))
        await ws.send_json(dict(type="auth_ok"))
        self.assertEqual(await ws.receive_json(),
                         dict(id=1, type="sendspin/get_pairing_token", client_id=self.cid))
        await ws.send_json(dict(id=1, type="result", success=True, result=dict(token=self.token)))
        return ws

    async def test_auto_then_reconnect_without_token(self):
        client = await connect_echo(self.server, self.url, self.cid, self.home)
        self.assertTrue(client.is_paired and client.available)
        self.assertEqual(client.client_id, self.cid)
        self.assertEqual((self.auths, self.dials), (1, 1))
        self.assertNotIn(self.token, self.path.read_text())
        self.assertNotIn(self.home.token, self.path.read_text())
        await self.server.close()
        other = await self.new_server()
        client = await connect_echo(other, self.url, self.cid, self.home)
        self.assertTrue(client.is_paired and client.available)
        self.assertEqual((self.auths, self.dials), (1, 2))
        self.assertIsNone(await other.pairing_store.unpaired_approval(self.cid))

    async def test_manual_bypasses_ha(self):
        client = await connect_echo(self.server, self.url, self.cid, self.home, self.token)
        self.assertTrue(client.is_paired and client.available)
        self.assertEqual((self.auths, self.dials), (0, 1))

    async def test_missing_and_mismatched_never_dial(self):
        for token in (None, "invalid", encode_psk_token(
                PSKPairingToken(Identity.generate().peer_id, generate_psk()))):
            self.token = token
            with self.assertRaises(PairRequired) as caught:
                await connect_echo(self.server, self.url, self.cid, self.home)
            self.assertNotIn(str(token), str(caught.exception))
        self.assertEqual((self.auths, self.dials), (3, 0))
        self.assertIsNone(await self.server.pairing_store.unpaired_approval(self.cid))

    async def test_refuse_guest_and_unsafe_addresses(self):
        for url in ("ws://example.invalid:8927/sendspin", f"ws://{LOOPBACK}:1234/sendspin?token=x",
                    f"ws://{LOOPBACK}@other:80/sendspin", f"ws://{NON_LAN}:8927/sendspin"):
            with self.assertRaises((ValueError, RuntimeError)):
                await connect_echo(self.server, url, self.cid, self.home)
        await self.server.approve_unpaired(self.cid)
        with self.assertRaises(PairRequired):
            await connect_echo(self.server, self.url, self.cid, self.home)
        self.assertEqual((self.auths, self.dials), (0, 0))

    async def test_timeout_withdraws_background_dial(self):
        async def hold(*args, **kw):
            await asyncio.Event().wait()
        with (patch("directecho._TIMEOUT", .05),
              patch.object(self.server, "connect_to_client_and_wait", side_effect=hold),
              patch.object(self.server, "disconnect_from_client") as stop):
            with self.assertRaises(PairRequired):
                await connect_echo(self.server, self.url, self.cid, self.home, self.token)
            stop.assert_called_once_with(self.url)

    async def test_address_changed_to_another_device(self):
        wrong_device = Identity.generate().peer_id
        token = encode_psk_token(PSKPairingToken(wrong_device, generate_psk()))
        with patch("directecho._TIMEOUT", .4):
            with self.assertRaises(PairRequired):
                await connect_echo(self.server, self.url, wrong_device, self.home, token)
        self.assertGreater(self.dials, 0)
        self.assertFalse(self.server.connected_clients)
        self.assertEqual(await self.server.pairing_store.list_records(), [])
        self.assertEqual(await self.server.pairing_store.list_unpaired_approvals(), [])

    async def test_unpaired_or_wrong_client_is_never_returned(self):
        for cid, paired in [(self.cid, False), (Identity.generate().peer_id, True)]:
            response = SimpleNamespace(client_id=cid, is_connected=True, available=True,
                                       is_paired=paired)
            with (patch.object(self.server, "connect_to_client_and_wait"),
                  patch.object(self.server, "get_client", return_value=response),
                  patch.object(self.server, "disconnect_from_client") as stop):
                with self.assertRaises(PairRequired):
                    await connect_echo(self.server, self.url, self.cid, self.home, self.token)
                stop.assert_called_once_with(self.url)
