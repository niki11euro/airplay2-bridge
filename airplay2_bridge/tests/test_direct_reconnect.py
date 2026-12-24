"""Passive Echo reattachment. No network, active dials or physical devices."""
import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock

from aiosendspin.models.types import GoodbyeReason
from aiosendspin.server import ClientDisconnectedEvent

from blockaudio import Record
from blockclock import raw_ns
from directroom import DirectRoom


def peer(cid="echo-id"):
    role = Mock()
    role.get_player_volume.return_value = 15
    role.get_output_delay_us.return_value = 0
    role.get_min_buffer_us.return_value = 0
    stream = Mock(is_stopped=False)
    stream.commit_audio = AsyncMock(side_effect=lambda *, play_start_us: play_start_us)
    group = SimpleNamespace(stop=AsyncMock(), start_stream=Mock(return_value=stream),
                            has_active_stream=False)
    device = SimpleNamespace(client_id=cid, group=group, is_connected=True, available=True,
                             is_paired=True, roles_by_family=Mock(return_value=[role]),
                             awaits_role_state=Mock(return_value=False),
                             awaits_playback=Mock(return_value=False))
    group.clients = [device]
    return device


class EchoReconnect(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.echo, self.radio = peer(), peer("radio-id")
        self.server = Mock()
        self.server.clock.now_us.return_value = 10_000_000
        self.manager = SimpleNamespace(peers={"echo": self.echo, "radio": self.radio},
                                       echo=self.echo, server=self.server)
        cfg = dict(name="Echo", entity="media_player.echo", provider="vban_receiver--echo")
        self.room = DirectRoom("echo", cfg, SimpleNamespace(call=AsyncMock()), Mock(), self.manager)
        self.room.configure(dict(buffer_correction=True, buffer_diagnostics=False))
        self.room.event("start", None)
        self.block()
        await self.room._tick()
        self.assertTrue(self.room.owned())

    def block(self):
        self.room.block(Record(bytes(1200*8), raw_ns()+900_000_000, 0, False, False, 1, False))

    def disconnect(self, reason):
        self.echo.is_connected = False
        self.room._server_event(self.server, ClientDisconnectedEvent("echo-id", reason))

    async def asyncTearDown(self):
        await self.room._end()
        self.server.connect_to_client.assert_not_called()
        self.server.request_client_playback_connection.assert_not_called()
        self.server.reclaim_client_for_playback.assert_not_called()
        self.radio.group.start_stream.assert_not_called()
        self.radio.group.stop.assert_not_awaited()
        self.room.home.call.assert_not_awaited()

    async def test_replacement_drops_audio_and_volume_until_fresh_timestamp(self):
        r = self.room
        r.chunks.append((1234, b"expired"))
        r.pending = 80
        self.disconnect(GoodbyeReason.SHUTDOWN)
        self.assertFalse(r.rx.playing or r.owned() or r.chunks)
        self.assertIsNone(r.pending)
        self.assertIsNone(r.last_pts)
        r.event("volume", 65)
        self.block()
        self.assertFalse(r.chunks)
        new = self.server.get_client.return_value = peer()
        await r._tick()
        self.assertIs(r.peer, new)
        self.assertIs(self.manager.echo, new)
        self.assertIs(self.manager.peers["echo"], new)
        self.assertIs(r.role, new.roles_by_family("player")[0])
        self.assertIsNone(r.pending)
        self.assertFalse(r.owned())
        new.group.start_stream.assert_not_called()
        self.server.clock.now_us.return_value = 99_000_000
        self.block()
        await r._tick()
        self.assertTrue(r.owned())
        self.assertGreater(r.last_pts, 100_000_000)
        r.stream.commit_audio.assert_awaited_once()
        r.role.set_player_volume.assert_not_called()

    async def test_still_connected_between_ticks_new_role_and_previous_yield(self):
        r = self.room
        r.yielded, r.issue = True, "Zeitversatz verworfen"
        self.disconnect(GoodbyeReason.RESTART)
        self.echo.is_connected = True
        new_role = self.echo.roles_by_family.return_value[0] = Mock()
        self.server.get_client.return_value = self.echo
        await r._tick()
        self.assertIs(r.role, new_role)
        self.assertTrue(r.yielded)
        self.assertEqual(r.issue, "Zeitversatz verworfen")
        self.block()
        self.assertFalse(r.chunks)

    async def test_unavailable_missing_auth_group_or_foreign_stream_are_blocked(self):
        self.disconnect(None)
        for field in ("unknown", "wrong", "offline", "unpaired", "unavailable",
                      "no_role", "awaiting", "group", "occupied"):
            p = peer()
            if field == "wrong":
                p.client_id = "other"
            if field == "offline":
                p.is_connected = False
            if field == "unpaired":
                p.is_paired = False
            if field == "unavailable":
                p.available = False
            if field == "no_role":
                p.roles_by_family.return_value = []
            if field == "awaiting":
                p.awaits_role_state.return_value = True
            if field == "group":
                p.group.clients.append(self.radio)
            if field == "occupied":
                p.group.has_active_stream = True
            self.server.get_client.return_value = None if field == "unknown" else p
            await self.room._tick()
            self.block()
            self.assertTrue(self.room._lost, field)
            self.assertFalse(self.room.chunks, field)
            p.group.start_stream.assert_not_called()
            p.group.stop.assert_not_awaited()

    async def test_takeover_cannot_restart_existing_airplay_or_stop_other_group(self):
        r = self.room
        old = self.echo.group
        old.clients.append(self.radio)
        self.echo.group = self.radio.group
        self.disconnect(GoodbyeReason.ANOTHER_SERVER)
        self.server.get_client.return_value = peer()
        await r._tick()
        old.stop.assert_not_awaited()
        self.block()
        await r._tick()
        self.assertTrue(r.yielded)
        self.assertFalse(r.chunks or r.owned())
        r.peer.group.start_stream.assert_not_called()

    async def test_loss_before_airplay_start_and_event_listener_cleanup(self):
        r = self.room
        r.event("stop", None)
        self.server.get_client.return_value = None
        task = asyncio.create_task(r.control())
        try:
            await asyncio.sleep(0)
            on_event = self.server.add_event_listener.call_args.args[0]
            on_event(self.server, ClientDisconnectedEvent("radio-id", None))
            self.assertFalse(r._lost)
            on_event(self.server, ClientDisconnectedEvent("echo-id", None))
            r.event("start", None)
            self.block()
            self.assertFalse(r.chunks)
        finally:
            r.closing = True
            r.changed.set()
            await asyncio.wait_for(task, 1)
        self.server.add_event_listener.return_value.assert_called_once_with()
