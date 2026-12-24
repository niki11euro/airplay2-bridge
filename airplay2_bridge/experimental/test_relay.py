"""Loopback integration: real Sendspin server, client, HTTP and AVTransport."""
from directnetwork import LOOPBACK
import asyncio
import random
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from array import array

from aiohttp import ClientSession
from aiosendspin.noise import Identity, InMemoryClientPairingStore

from . import test_dlna_control as fixture
from .dlna_control import DlnaControl
from .relay import Relay, Output, CONTENT, player
from .fake_source import Source

LOCAL = LOOPBACK


def swapped(pcm):
    words = array("h", pcm)
    words.byteswap()
    return words.tobytes()


class RoundTrip(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.radio = fixture.TestDlnaControl()
        # Reuse only the AVTransport test server, no real renderer.
        await self.radio.asyncSetUp()
        self.addAsyncCleanup(self.radio.server.close)
        self.radio.rel_time = "00:00:01"
        self.device = await self.enterAsyncContext(
            DlnaControl(self.radio.url, expected_model="DigitRadio580"))
        self.http = await self.enterAsyncContext(ClientSession())
        self.c = player(Identity.generate(), InMemoryClientPairingStore(), delay_ms=480)
        # Temporary guest session only on a server created inside this test.
        await self.c.set_unpaired_access(enabled=True)
        self.addAsyncCleanup(self.c.disconnect)

    async def collect(self):
        async with asyncio.timeout(7):
            while self.radio.state != "PLAYING":
                await asyncio.sleep(.005)
            uri = self.radio.media
            async with self.http.get(uri + "x") as bad:
                self.assertEqual(bad.status, 404)
            async with self.http.head(uri) as head:
                self.assertEqual(head.status, 200)
                self.assertEqual(await head.read(), b"")
            async with self.http.get(uri, headers={"Range":"bytes=50-"}) as bad:
                self.assertEqual(bad.status, 416)
            async with self.http.get(uri) as r:
                self.assertEqual(r.status, 200)
                async with self.http.get(uri) as second:
                    self.assertEqual(second.status, 409)
                content_type = r.headers["Content-Type"]
                first = await r.content.read(1)
                start = self.c.now_us()
                data = first + await r.read()
                return data, content_type, start

    async def run_audio(self, codec):
        pcm = random.Random(420).randbytes(192000)
        t0 = []
        self.c.add_audio_chunk_listener(
            lambda stamp, *_: t0.append(self.c.compute_play_time(stamp)))
        with patch("aiosendspin.server.server.AsyncZeroconf", side_effect=AssertionError("mDNS")):
            async with Source() as src, Relay(self.c, self.device, LOCAL, LOCAL,
                                              codec=codec, observe=True) as relay:
                await self.c.connect(src.url)
                _, result = await asyncio.gather(src.play(pcm), self.collect())
                data, kind, start = result
                self.assertEqual(kind, CONTENT[codec])
                self.assertEqual(relay.stats.started,1)
                self.assertGreater(relay.stats.pos_reads,0)
                self.assertGreater(relay.stats.sent,30)
                self.assertEqual((relay.stats.unsynced,relay.stats.overflow,relay.stats.late),(0,0,0))
                # Test only the scheduler relative to its planned time. It
                # says nothing about a radio DAC or the speaker in the room.
                expected_us = t0[0] - (23021 if codec == "mp3" else 0)
                self.assertLess(abs(start-expected_us), 50000)
                self.assertEqual(self.radio.state,"STOPPED")
                self.assertEqual(self.radio.actions.count("Play"),1)
                self.assertEqual(self.radio.actions.count("Stop"),1)
                async with self.http.get(self.radio.media) as old:
                    self.assertEqual(old.status,404)
                print(codec, "bytes",len(data), "first read vs due (us)",start-expected_us, relay.stats)
        return pcm, data

    async def test_real_sendspin_to_dlna_l16(self):
        pcm,out = await self.run_audio("l16")
        self.assertEqual(out,swapped(pcm))

    async def test_real_sendspin_to_dlna_mp3(self):
        _,out = await self.run_audio("mp3")
        self.assertEqual(len(out)%960,0)
        self.assertGreaterEqual(len(out),38*960)
        self.assertTrue(all(out[pos:pos+2] == b"\xff\xfb" for pos in range(0,len(out),960)))

    async def test_group_has_matching_clock_for_direct_and_virtual_player(self):
        # The second real SDK client emulates a direct Sendspin speaker,
        # without an OS audio device or a loudspeaker. Compare timestamp AND data.
        peer=player(Identity.generate(),InMemoryClientPairingStore(),delay_ms=0)
        await peer.set_unpaired_access(enabled=True)
        self.addAsyncCleanup(peer.disconnect)
        direct,via=[],[]
        self.c.add_audio_chunk_listener(lambda ts,b,*_: via.append((ts,b)))
        peer.add_audio_chunk_listener(lambda ts,b,*_: direct.append((ts,b)))
        pcm=random.Random(479).randbytes(192000)
        async with Source() as src, Relay(self.c,self.device,LOCAL,LOCAL) as relay:
            await self.c.connect(src.url)
            await peer.connect(src.url)
            _, result=await asyncio.gather(src.play(pcm,count=2),self.collect())
            self.assertEqual(len(via),40)
            self.assertEqual(len(direct),len(via))
            self.assertEqual([x[0] for x in direct],[x[0] for x in via])
            self.assertEqual(b"".join(x[1] for x in direct),pcm)
            self.assertEqual(result[0],swapped(pcm))
            self.assertEqual(relay.stats.late,0)
            print("Two players:",len(via),"identical server timestamps, direct PCM and DLNA L16 match")

    async def test_bounds_and_epoch_reset(self):
        relay=Relay(self.c,self.device,LOCAL,LOCAL)
        with patch.object(type(self.c),"is_time_synchronized",return_value=True):
            relay.playing=True
            out=relay.current=Output(relay)
            for i in range(8):
                out.feed(i*1000000, bytes(192000))
            self.assertTrue(out.ended.is_set())
            self.assertEqual(relay.stats.overflow,1)
            relay._clear(SimpleNamespace(payload=SimpleNamespace(roles=["player"])))
            self.assertIsNone(relay.current)
            self.assertTrue(relay.playing)
            self.assertNotEqual(out.path, Output(relay).path)
            relay._end()
            self.assertFalse(relay.playing)

    async def test_no_late_burst_or_unsynced_samples(self):
        relay=Relay(self.c,self.device,LOCAL,LOCAL)
        out=Output(relay)
        out.feed(12000, bytes(1920))
        self.assertEqual(out.queue.qsize(),0)
        self.assertEqual(relay.stats.unsynced,1)
        with patch.object(type(self.c),"is_time_synchronized",return_value=True), \
             patch.object(type(self.c),"compute_play_time",return_value=0):
            out.feed(15000,bytes(1920))
            job=asyncio.create_task(out.pump(None))
            await asyncio.sleep(.02)
            job.cancel()
            await asyncio.gather(job, return_exceptions=True)
            self.assertEqual(relay.stats.late,1)
            self.assertEqual(relay.stats.sent,0)
