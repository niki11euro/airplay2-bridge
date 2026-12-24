"""AirPlay routing with HA state deltas, no sockets, audio or real players."""
import asyncio
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import bridge
from controls import Home


PHYSICAL = f"media_player.digitradio580_{bytes(range(6)).hex()}"
VIRTUAL = bridge.SENDSPIN_ENTITY
ECHO = "media_player.echo"
RADIO_URI = "vban_receiver--radio://audio_source/main"
ECHO_URI = "vban_receiver--echo://audio_source/main"


def play(entity, uri=RADIO_URI):
    return ("play_media", dict(entity_id=entity, media_content_type="music", media_content_id=uri))


class RadioRouteTest(unittest.IsolatedAsyncioTestCase):
    async def setup_rooms(self, *, direct=True):
        self.home = Home("fixture")
        self.home.is_radio_player = AsyncMock(return_value=True)
        self.messages = []
        self.clock = self.enterContext(patch.object(bridge, "time"))
        self.clock.monotonic.return_value = 100.
        self.enterContext(patch.object(bridge, "Output", side_effect=lambda *a: Mock(
            last=None, drops=0, gaps=0)))
        self.spin = dict(synced=True, delay_ms=420, applied_ms=420, saved_ms=420, codec="l16",
                         saved_codec="l16", seq=1, session="private-session",
                         stats=dict(started=1, clears=0, errors=0, late=0, overflow=0,
                                    unsynced=0, trim_changes=0, sent=100, pos_reads=8))
        self.companion = SimpleNamespace(
            direct=direct, persistent=True, ready=True, active=True, stream_owned=False,
            status=Mock(return_value=self.spin),
            yield_to_radio=AsyncMock(side_effect=lambda: self.messages.append(("yield", {}))))
        self.rooms = {}
        for key, entity, delay in (("radio", PHYSICAL, -850), ("echo", ECHO, 100)):
            cfg = dict(name=key, entity=entity, latency_ms=delay, provider="vban_receiver--" + key)
            room = bridge.Room(key, cfg, self.home, Mock())
            if key == "radio":
                room.bind_companion(self.companion)
            self.home.rooms[entity] = self.rooms[key] = room
            room.rx.command = Mock(return_value=True)
            room.task = asyncio.create_task(room.control())
            self.addAsyncCleanup(self.cancel, room.task)
        self.radio = self.rooms["radio"]
        self.echo = self.rooms["echo"]
        self.home.ws = Mock(send=AsyncMock(side_effect=self.acknowledge))
        self.home.ready.set()
        self.home.change({"a": {
            PHYSICAL: {"s": "idle", "a": {"volume_level": .31}},
            VIRTUAL: {"s": "idle", "a": {"volume_level": .99, "group_members": []}},
            ECHO: {"s": "idle", "a": {"volume_level": .24}},
        }})
        await self.tick()

    async def cancel(self, task):
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    def acknowledge(self, raw):
        msg = json.loads(raw)
        self.assertEqual((msg["type"], msg["domain"]), ("call_service", "media_player"))
        self.messages.append((msg["service"], msg["service_data"]))
        self.home.pending[msg["id"]].set_result(True)

    async def tick(self):
        await asyncio.sleep(0)
        for room in self.rooms.values():
            if room.task.done():
                room.task.result()
        self.assertFalse(self.home.pending)

    def change(self, entity, state, **attrs):
        self.home.change({"c": {entity: {"+": {"s": state, "a": attrs}}}})

    async def airplay(self, room, active):
        room.rx.active = active
        room.event("start" if active else "stop", None)
        await self.tick()

    async def volume(self, value):
        self.clock.monotonic.return_value += 3
        self.radio.event("volume", value)
        await self.tick()

    async def test_measurement_distinguishes_hardware_and_virtual_groups(self):
        await self.setup_rooms()
        for entity, room in ((ECHO, self.echo), (PHYSICAL, self.radio), (VIRTUAL, self.radio)):
            self.change(entity, "idle", group_members=[entity])
            self.assertFalse(room.snapshot()["grouped"])
            self.change(entity, "idle", group_members=[entity, "media_player.other"])
            self.assertTrue(room.snapshot()["grouped"])
            self.home.change({"c": {entity: {"-": {"a": ["group_members"]}}}})
            self.assertFalse(room.snapshot()["grouped"])
        self.assertEqual(self.echo.snapshot()["volume_pct"], 24)
        self.assertEqual(self.radio.snapshot()["volume_pct"], 31)
        self.change(VIRTUAL, "idle", volume_level=.87)
        self.assertEqual(self.radio.snapshot()["volume_pct"], 31)
        self.change(PHYSICAL, "idle", volume_level=.49)
        self.assertEqual(self.radio.snapshot()["volume_pct"], 49)
        self.assertEqual(self.messages, [])

    async def test_measurement_needs_confirmed_online_source_and_active_http(self):
        await self.setup_rooms()
        self.assertFalse(self.radio.snapshot()["route_ready"])
        await self.airplay(self.radio, True)
        self.change(VIRTUAL, "playing", media_content_id=RADIO_URI)
        self.assertFalse(self.radio.snapshot()["route_ready"])
        self.companion.stream_owned=True
        self.assertTrue(self.radio.snapshot()["route_ready"])
        self.change(PHYSICAL, "unavailable")
        self.assertFalse(self.radio.snapshot()["route_ready"])
        self.change(PHYSICAL, "idle")
        self.change(VIRTUAL, "playing", media_content_id="other")
        self.assertFalse(self.radio.snapshot()["route_ready"])
        await self.airplay(self.echo, True)
        self.change(ECHO, "playing", media_content_id=ECHO_URI)
        self.assertTrue(self.echo.snapshot()["route_ready"])
        self.change(ECHO, "unavailable")
        self.assertFalse(self.echo.snapshot()["route_ready"])

    async def test_measurement_stamp_ignores_steady_progress_and_detects_route_changes(self):
        await self.setup_rooms()
        self.assertIsNone(self.echo.snapshot()["route_stamp"])
        self.assertFalse(self.echo.snapshot()["route_changed"])
        snapshot=self.radio.snapshot
        stamp=snapshot()["route_stamp"]
        self.assertRegex(stamp, r"^[0-9.]+$")
        self.assertFalse(snapshot()["route_changed"])
        stats=self.spin["stats"]
        stats.update(sent=200, pos_reads=10)
        self.radio.set_probe(0, owner="owner", muted=True)
        self.assertEqual(snapshot()["route_stamp"], stamp)
        self.radio.set_probe(0)
        self.assertEqual(snapshot()["route_stamp"], stamp)
        for key in ("started","errors","late","unsynced","overflow","clears","trim_changes"):
            with patch.dict(stats, {key:stats[key]+1}):
                self.assertNotEqual(snapshot()["route_stamp"], stamp)
        with patch.dict(self.spin, seq=2):
            self.assertNotEqual(snapshot()["route_stamp"], stamp)
        for change in (dict(synced=False),dict(delay_ms=445),dict(applied_ms=435),
                       dict(saved_ms=None),dict(codec="mp3")):
            with patch.dict(self.spin, change):
                self.assertTrue(snapshot()["route_changed"])
        self.companion.direct=False
        self.change(VIRTUAL, "idle", group_members=[VIRTUAL, ECHO])
        self.assertIsNone(snapshot()["route_stamp"])
        self.assertFalse(snapshot()["grouped"])
        self.assertEqual(self.messages, [])

    async def test_radio_uses_virtual_transport_and_echo_keeps_its_source(self):
        await self.setup_rooms()
        self.assertEqual(bridge.SENDSPIN_ENTITY, VIRTUAL)
        self.assertIs(self.home.rooms[PHYSICAL], self.radio)
        self.assertIs(self.home.rooms[VIRTUAL], self.radio.target)
        self.assertTrue(self.radio.target.local)
        self.assertEqual(self.radio.play_entity, VIRTUAL)
        await self.airplay(self.radio, True)
        self.companion.stream_owned = True
        self.change(VIRTUAL, "playing", media_content_id=RADIO_URI)
        await self.airplay(self.echo, True)
        self.change(ECHO, "playing", media_content_id=ECHO_URI)
        self.assertTrue(self.radio.ours and self.echo.ours)
        self.assertEqual((self.radio.rx.offset_ms, self.echo.rx.offset_ms), (-850, 100))
        await self.airplay(self.radio, False)
        self.assertTrue(self.echo.rx.playing)
        self.assertEqual(self.messages, [
            play(VIRTUAL), play(ECHO, ECHO_URI), ("media_stop", {"entity_id": VIRTUAL})])
        self.companion.yield_to_radio.assert_not_awaited()

    async def test_volume_requires_both_virtual_playback_and_owned_radio_stream(self):
        await self.setup_rooms()
        await self.airplay(self.radio, True)
        await self.volume(95)  # sender default
        self.companion.stream_owned = True
        await self.volume(63)  # HA has not confirmed the requested source yet
        self.assertEqual(self.messages, [play(VIRTUAL)])
        self.companion.stream_owned = False
        self.change(VIRTUAL, "playing", media_content_id=RADIO_URI, volume_level=.97)
        await self.volume(54)  # renderer has not opened our stream yet
        self.assertEqual(self.messages, [play(VIRTUAL)])
        self.assertEqual(self.radio.rx.volume, 31)
        self.companion.stream_owned = True
        await self.volume(45)
        self.assertEqual(self.messages, [
            play(VIRTUAL), ("volume_set", {"entity_id": PHYSICAL, "volume_level": .45})])

    async def blocked_start(self, entity, state, **attrs):
        await self.setup_rooms()
        self.change(entity, state, **attrs)
        await self.airplay(self.radio, True)
        await self.volume(90)
        await self.volume(40)
        await self.airplay(self.radio, False)
        self.assertEqual(self.messages, [])
        self.companion.yield_to_radio.assert_not_awaited()

    async def test_offline_virtual_target_never_falls_back_to_physical(self):
        await self.blocked_start(VIRTUAL, "unavailable")

    async def test_virtual_entity_identity_mismatch_never_starts_playback(self):
        await self.setup_rooms()
        self.home.is_radio_player.return_value = False
        await self.airplay(self.radio, True)
        self.home.is_radio_player.assert_awaited()
        self.assertEqual(self.messages, [])

    async def test_grouped_virtual_target_does_not_hijack_echo(self):
        await self.blocked_start(VIRTUAL, "idle", group_members=[VIRTUAL, ECHO])

    async def test_grouped_physical_player_does_not_hijack_echo(self):
        await self.blocked_start(PHYSICAL, "idle", group_members=[PHYSICAL, ECHO])

    async def test_late_verification_never_starts_an_ended_session(self):
        await self.setup_rooms()
        verified = asyncio.Event()
        self.home.is_radio_player.side_effect = verified.wait
        await self.airplay(self.radio, True)
        await self.airplay(self.radio, False)
        verified.set()
        await self.tick()
        self.assertEqual(self.messages, [])

    async def test_routing_switch_is_idle_and_clears_old_claim(self):
        await self.setup_rooms(direct=False)
        self.radio.claimed = True
        self.radio.stop_before = 9999
        self.companion.direct = True
        self.radio.refresh_route()
        await self.tick()
        self.assertFalse(self.radio.claimed)
        self.assertEqual(self.radio.stop_before, 0)
        self.assertEqual(self.radio.level, 31)
        self.assertEqual(self.messages, [])
        await self.airplay(self.radio, True)
        self.assertEqual(self.messages, [play(VIRTUAL)])

    async def test_foreign_virtual_source_is_left_alone(self):
        await self.blocked_start(VIRTUAL, "playing", media_content_id="spotify:track:other")

    async def test_foreign_physical_playback_is_left_alone(self):
        await self.blocked_start(PHYSICAL, "playing", media_content_id="spotify:track:other")

    async def test_virtual_takeover_cancels_pending_volume_and_stop(self):
        await self.setup_rooms()
        await self.airplay(self.radio, True)
        self.companion.stream_owned = True
        self.change(VIRTUAL, "playing", media_content_id=RADIO_URI, source="DigiAirPlay")
        await self.volume(90)
        self.clock.monotonic.return_value += 3
        self.radio.event("volume", 42)
        # A stale source label must not override a new media URI.
        self.change(VIRTUAL, "playing", media_content_id="spotify:track:other")
        await self.tick()
        await self.airplay(self.radio, False)
        self.assertEqual(self.messages, [play(VIRTUAL)])

    async def test_original_route_yields_before_physical_play(self):
        await self.setup_rooms(direct=False)
        self.assertEqual(self.radio.play_entity, PHYSICAL)
        await self.airplay(self.radio, True)
        self.change(PHYSICAL, "playing", media_content_id=RADIO_URI)
        await self.airplay(self.radio, False)
        self.companion.yield_to_radio.assert_awaited_once()
        self.assertEqual(self.messages, [
            ("yield", {}), play(PHYSICAL), ("media_stop", {"entity_id": PHYSICAL})])
