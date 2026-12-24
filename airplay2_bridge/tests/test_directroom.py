"""Real Sendspin WebSockets over loopback. No mDNS, VBAN, HA, DAC or LAN."""
from directnetwork import LOOPBACK
import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from aiosendspin.noise import Identity, InMemoryClientPairingStore

from blockaudio import Record
from blockclock import raw_ns
from directroom import DirectRoom, RESERVE
from experimental.fake_source import Source
from experimental.relay import player


async def until(condition):
    async with asyncio.timeout(4):
        while not condition():
            await asyncio.sleep(.005)


class DirectRoomIntegration(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(patch("aiosendspin.server.server.AsyncZeroconf",
                                side_effect=AssertionError("No mDNS")))
        self.vban = self.enterContext(patch("bridge.Output", side_effect=AssertionError("No VBAN")))
        self.home = SimpleNamespace(call=AsyncMock(side_effect=AssertionError("No HA")))
        src = await self.enterAsyncContext(Source())
        self.assertTrue(src.url.startswith(f"ws://{LOOPBACK}:"))
        self.manager = SimpleNamespace(peers={}, server=src._server,
                                       radio=SimpleNamespace(stats=lambda: {"stream_owned": True}))
        self.stamps, self.events, self.rooms = {}, {}, {}
        for key, delay in (("echo", 0), ("radio", 420)):
            client = player(Identity.generate(), InMemoryClientPairingStore(), delay_ms=delay,
                            cold_ms=500, live_buffer_ms=500)
            await client.set_unpaired_access(enabled=True)
            self.addAsyncCleanup(client.disconnect)
            self.stamps[key], self.events[key] = [], []
            client.add_audio_chunk_listener(
                lambda ts, pcm, *_, k=key: self.stamps[k].append((ts, pcm)))
            client.add_stream_start_listener(lambda *_, k=key: self.events[k].append("start"))
            client.add_stream_end_listener(lambda *_, k=key: self.events[k].append("end"))
            async with asyncio.timeout(5):
                await client.connect(src.url)
                peers = self.manager.peers
                await until(lambda: len(src._server.connected_clients) > len(peers))
                peer, = [c for c in src._server.connected_clients if c not in peers.values()]
                peers[key] = peer
                await src._server.approve_unpaired(peer.client_id)
                await until(lambda: peer.available and peer.roles_by_family("player")
                            and not peer.awaits_role_state("player")
                            and peer.roles_by_family("player")[0].get_audio_requirements()
                            and client.is_time_synchronized())
            config = dict(name=key, entity="media_player." + key, provider="vban_receiver--" + key)
            room = DirectRoom(key, config, self.home, Mock(), self.manager)
            room.configure(dict(buffer_correction=True, buffer_diagnostics=False))
            self.rooms[key] = room
        self.assertIsNot(self.manager.peers["echo"].group, self.manager.peers["radio"].group)
        for room in self.rooms.values():
            room.task = asyncio.create_task(room.control())
        self.addAsyncCleanup(self.shutdown)

    async def shutdown(self):
        for room in self.rooms.values():
            room.closing = True
            room.changed.set()
        async with asyncio.timeout(5):
            await asyncio.gather(*(r.task for r in self.rooms.values()))
        self.vban.assert_not_called()
        self.home.call.assert_not_called()

    def submit(self, key, origin_ns, first, count):
        room = self.rooms[key]
        for i in range(first, first+count):
            when = origin_ns - RESERVE*1_000_000 + i*25_000_000
            room.rx.on_block(Record(bytes(1200*8), when, i*1200, False, False, i, False))

    async def test_staggered_independent_groups_and_flush(self):
        echo, radio = self.rooms["echo"], self.rooms["radio"]
        # The same intended AirPlay instant in both receivers. The second peer
        # starts later and declares 420 ms output delay, but its wire PTS must
        # still agree with the first. Small tolerance for paired clock reads.
        origin = raw_ns() + 1_800_000_000
        expected = self.manager.server.clock.now_us() + 1_800_000
        echo.rx._item(b"ssnc", b"abeg", "")
        self.submit("echo", origin, 0, 12)
        await until(lambda: len(self.stamps["echo"]) >= 12)
        await asyncio.sleep(.12)
        self.assertFalse(self.events["radio"])
        radio.rx._item(b"ssnc", b"abeg", "")
        self.submit("radio", origin, 0, 12)
        await until(lambda: len(self.stamps["radio"]) >= 12)
        for key, room in self.rooms.items():
            batch = self.stamps[key]
            self.assertEqual(self.events[key], ["start"])
            self.assertEqual(len(batch), 12)
            anchor = batch[0][0]
            self.assertAlmostEqual(anchor, expected, delta=2000)
            for i, (ts, pcm) in enumerate(batch):
                self.assertEqual(ts, anchor+i*25000)
                self.assertEqual(pcm, bytes(4800))
            status = room.snapshot()
            self.assertTrue(status["native_direct"] and status["route_ready"])
            self.assertEqual(status["sent"], 12)
            self.assertEqual(status["drops"], 0)
            self.assertEqual(status["gaps"], 0)
            self.assertFalse(room.issue)
        self.assertAlmostEqual(self.stamps["echo"][0][0], self.stamps["radio"][0][0], delta=2000)

        # Queue two blocks without yielding. The flush must invalidate these,
        # stop only the affected group and leave the other clock uninterrupted.
        self.submit("echo", origin, 12, 2)
        self.assertEqual(len(echo.chunks), 2)
        echo.rx.on_block(Record(b"", None, 0, True, False, 14, False))
        self.assertFalse(echo.chunks)
        await until(lambda: "end" in self.events["echo"])
        self.assertEqual(len(self.stamps["echo"]), 12)
        self.assertFalse(echo.owned())
        self.assertTrue(radio.owned())
        self.submit("radio", origin, 12, 4)
        await until(lambda: len(self.stamps["radio"]) >= 16)
        self.assertEqual(self.stamps["radio"][-1][0], self.stamps["radio"][0][0]+15*25000)
        self.assertEqual(self.events["radio"], ["start"])

        self.submit("echo", origin, 20, 4)
        await until(lambda: len(self.stamps["echo"]) >= 16)
        self.assertAlmostEqual(self.stamps["echo"][12][0], expected+500_000, delta=2000)
        self.assertEqual(self.events["echo"], ["start", "end", "start"])
        echo.rx.on_block(Record(b"", None, 0, False, True, 24, False))
        await until(lambda: self.events["echo"].count("end") == 2)
        for room in self.rooms.values():
            room.rx._item(b"ssnc", b"aend", "")
        await until(lambda: "end" in self.events["radio"])
        for room in self.rooms.values():
            self.assertFalse(room.wanted)
            self.assertIsNone(room.stream)
            self.assertFalse(room.chunks)
            self.assertFalse(room.issue)


if __name__ == "__main__":
    unittest.main()
