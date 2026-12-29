"""Radio-only direct mode, using a local DLNA fixture and no Echo services."""
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from aiosendspin.noise import Identity
from bridge import Runtime
from controls import Home, SENDSPIN_ENTITY
from directmanager import DirectManager
from directnetwork import LOOPBACK
from experimental import test_dlna_control as dlna
from experimental.companion import renderer_id, stored_identity
from panel import Problem


class TestRadioOnly(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory())) / "direct"
        self.entity = "media_player.digitradio580_" + bytes(range(6)).hex()
        self.radio = dlna.TestDlnaControl()
        await self.radio.asyncSetUp()
        self.addAsyncCleanup(self.radio.server.close)
        self.radio.udn = f"<UDN>{renderer_id(self.entity)}</UDN>"
        self.discover = self.enterContext(patch("directradio.discover", return_value=self.radio.url))
        self.enterContext(patch("bridge.Receiver.start", new_callable=AsyncMock))
        self.enterContext(patch("bridge.Output", side_effect=lambda *a: Mock(gaps=0, drops=0, last=None)))
        self.forbidden = [self.enterContext(patch(name, side_effect=AssertionError)) for name in (
            "directmanager.DirectManager._url", "directmanager.connect_echo",
            "directmanager.FileServerPairingStore.open", "aiosendspin.server.server.AsyncZeroconf")]
        self.store = SimpleNamespace(
            devices={"radio": dict(name="Radio", entity=self.entity, latency_ms=-265,
                                    provider="vban_receiver--fixture")},
            settings=dict(buffer_correction=True, adaptive_timing=True, buffer_diagnostics=False),
            revision=3)
        home = Home("fixture")
        home.states = {self.entity: dict(s="idle", a={}), SENDSPIN_ENTITY: dict(s="unavailable", a={})}
        home.ready.set()
        self.rt = Runtime(home, SimpleNamespace(withdraw=AsyncMock()), None, blockaudio=True)
        self.rt.visible = lambda room: True
        self.rt.companion = Mock(persistent=True, direct=True, codec="l16", relay=None,
                                 base_ms=440, delay_ms=440, renderer_entity=self.entity, stop=AsyncMock())
        self.manager()

    def manager(self):
        self.m = self.rt.native = DirectManager(self.rt, self.store, LOOPBACK, self.folder)
        return self.m

    async def asyncTearDown(self):
        await self.m.shutdown()
        for key in list(self.rt.rooms):
            await self.rt.close_room(key)
        for mock in self.forbidden:
            mock.assert_not_called()
        self.assertNotIn("Play", self.radio.actions)

    def legacy(self, **changes):
        identity = stored_identity(self.folder)
        profile = dict(version=1, server=identity.peer_id, codec="l16", delay_ms=440,
                       echo=dict(service="old-echo", client_id=Identity.generate().peer_id),
                       entities=["media_player.previous", self.entity, SENDSPIN_ENTITY])
        profile.update(changes)
        self.m.default.write_text(json.dumps(profile))
        self.m.default.chmod(0o600)
        return self.m.default.read_bytes()

    async def start_fallback(self):
        await self.rt.open_room("radio", self.store.devices["radio"], self.store.settings)

    async def command(self, action):
        await self.m.command(dict(action=action, revision=self.store.revision))
        if self.m.job:
            await self.m.job

    def check_direct(self):
        self.assertTrue(self.m.active, self.m.error)
        self.assertEqual(list(self.rt.rooms), ["radio"])
        self.assertEqual(list(self.m.peers), ["radio"])
        self.assertEqual(self.m.entities(), (self.entity, SENDSPIN_ENTITY))
        status = self.m.status()
        self.assertFalse(status["echo_enabled"])
        self.assertIsNone(status["echo"])
        self.assertFalse(status["authenticated"])
        self.assertFalse(status["needs_pairing"])
        self.assertEqual(status["ma_offsets"], {"radio": -265})
        self.assertTrue(status["dlna"]["synced"] and status["dlna"]["connected"])
        self.assertEqual(status["dlna"]["delay_ms"], 440)
        self.assertEqual(status["dlna"]["codec"], "l16")

    async def test_dual_default_survives_two_radio_only_boots(self):
        saved = self.legacy()
        for _ in range(2):
            self.manager()
            self.assertTrue(self.m.preferred, self.m.error)
            await self.m.bootstrap()
            self.check_direct()
            self.assertEqual(self.m.deadline, 0)
            await self.m.shutdown()
            self.assertFalse(self.rt.rooms)
            self.assertEqual(self.m.default.read_bytes(), saved)
            self.assertEqual({f.name for f in self.folder.iterdir()}, {"default.json", "player.key"})

    async def test_explicit_radio_default_restart_and_disable(self):
        await self.start_fallback()
        for action in ("bind", "pair", "prefer"):
            with self.assertRaises(Problem):
                await self.command(action)
        await self.command("start")
        self.check_direct()
        self.assertFalse(self.m.preferred)
        await self.command("prefer")
        saved = json.loads(self.m.default.read_text())
        self.assertEqual(saved["version"], 2)
        self.assertNotIn("echo", saved)
        self.assertEqual(saved["entities"], list(self.m.entities()))
        self.assertEqual(self.m.default.stat().st_mode & 0o777, 0o600)
        await self.m.shutdown()
        self.rt.companion.base_ms = self.rt.companion.delay_ms = 480
        self.assertFalse(self.manager().preferred)
        self.rt.companion.base_ms = self.rt.companion.delay_ms = 440
        self.manager()
        await self.m.bootstrap()
        self.check_direct()
        await self.command("stop")
        self.assertFalse(self.m.default.exists())
        self.assertEqual(list(self.rt.rooms), ["radio"])
        self.rt.companion.resume.assert_called_once()
        self.assertFalse(self.manager().preferred)

    async def test_automatic_start_still_waits_for_radio(self):
        self.legacy()
        self.manager()
        self.rt.home.states[self.entity]["s"] = "playing"
        await self.m.bootstrap()
        self.assertFalse(self.m.active)
        self.discover.assert_not_called()
        self.rt.home.states[self.entity]["s"] = "idle"
        await self.start_fallback()
        await self.m.expire()
        self.assertIsNotNone(self.m.job)
        await self.m.job
        self.check_direct()

    async def test_disable_inherited_preference_stays_disabled(self):
        self.legacy()
        self.manager()
        self.assertTrue(self.m.preferred)
        await self.command("stop")
        self.assertFalse(self.manager().preferred)
        await self.m.bootstrap()
        self.discover.assert_not_called()

    def test_bad_dual_profile_is_never_promoted(self):
        for fields in (dict(version=True), dict(delay_ms=440.0), dict(delay_ms=310),
                       dict(codec="mp3"), dict(server=Identity.generate().peer_id),
                       dict(entities=["media_player.old", "media_player.other", SENDSPIN_ENTITY]),
                       dict(entities=["media_player.old", self.entity, "media_player.other"]),
                       dict(entities=[self.entity, SENDSPIN_ENTITY]), dict(echo={}), dict(extra=1)):
            with self.subTest(fields=tuple(fields)):
                saved = self.legacy(**fields)
                self.assertFalse(self.manager().preferred)
                self.assertEqual(self.m.default.read_bytes(), saved)
