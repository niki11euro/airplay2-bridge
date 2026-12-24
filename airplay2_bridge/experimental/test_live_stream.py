"""Live timing changes on one uninterrupted Sendspin → HTTP loopback stream."""
from directnetwork import LOOPBACK
import asyncio
import random
import struct
import unittest
from array import array
from unittest.mock import patch

import av
from aiohttp import ClientSession
from aiosendspin.noise import Identity, InMemoryClientPairingStore

from . import test_dlna_control as fixture
from .audio import Packetizer
from .dlna_control import DlnaControl
from .fake_source import Source
from .relay import CONTENT, Relay, player


LOCAL = LOOPBACK
FRAMES_MS = 48
DURATION_MS = 3000
# Trigger on actual HTTP audio bytes, long after Sendspin queued the first blocks.
STEPS = ((240, 10), (1080, -5), (1920, 0))
# Source marker time and expected absolute advance in the steady part of each phase.
PROBES = ((100, 0), (650, 10), (950, 10), (1450, -5), (1750, -5), (2250, 0), (2650, 0))


def waveform():
    # Quiet non-repeating stereo samples make the PCM windows unique. Large
    # isolated impulses also survive lossy encoding at a precise frame index.
    pcm = bytearray(DURATION_MS * FRAMES_MS * 4)
    pcm[::2] = random.Random(580).randbytes(len(pcm) // 2)
    for ms, _ in PROBES:
        struct.pack_into("<hh", pcm, ms * FRAMES_MS * 4, 28000, 22000)
    return bytes(pcm)


class TestLiveStream(unittest.IsolatedAsyncioTestCase):
    async def read_stream(self, relay, radio, http):
        while radio.state != "PLAYING":
            await asyncio.sleep(.005)
        uri = radio.media
        self.assertTrue(uri.startswith(relay.url + "/"))
        output = relay.current
        actions = list(radio.actions)
        # L16 is stereo 48 kHz, MP3 is constant 320 kbit/s.
        bytes_ms = 4 * FRAMES_MS if relay.codec == "l16" else 40
        data = bytearray()
        async with http.get(uri, allow_redirects=False) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(response.headers["Content-Type"], CONTENT[relay.codec])
            previous = 0
            for when, advance in STEPS:
                data += await response.content.readexactly(when * bytes_ms - len(data))
                self.assertEqual(relay.applied_trim_ms, previous)
                self.assertIs(relay.current, output)
                self.assertEqual(radio.actions, actions)
                relay.set_trim(advance)
                previous = advance
            data += await response.content.readexactly(2760 * bytes_ms - len(data))
            self.assertEqual(relay.applied_trim_ms, 0)
            self.assertIs(relay.current, output)
            self.assertEqual(radio.actions, actions)
            data += await response.read()
        return bytes(data)

    async def exercise(self, codec):
        radio = fixture.TestDlnaControl()
        await radio.asyncSetUp()
        self.addAsyncCleanup(radio.server.close)
        device = await self.enterAsyncContext(DlnaControl(radio.url, expected_model="DigitRadio580"))
        http = await self.enterAsyncContext(ClientSession())
        client = player(Identity.generate(), InMemoryClientPairingStore(), delay_ms=480)
        await client.set_unpaired_access(enabled=True)
        self.addAsyncCleanup(client.disconnect)
        received, rendered = [], []
        client.add_audio_chunk_listener(lambda ts, pcm, *_: received.append((ts, pcm)))
        relay = Relay(client, device, LOCAL, LOCAL, codec=codec)
        pcm = waveform()
        feed = Packetizer.feed

        def capture(encoder, stamp, raw):
            rendered.append((stamp, len(raw) // 4))
            return feed(encoder, stamp, raw)

        with patch("aiosendspin.server.server.AsyncZeroconf", side_effect=AssertionError("mDNS")), \
                patch.object(Packetizer, "feed", capture), \
                patch.object(relay, "_request", wraps=relay._request) as requests:
            async with asyncio.timeout(15), Source() as src, relay:
                await client.connect(src.url)
                async with asyncio.TaskGroup() as jobs:
                    jobs.create_task(src.play(pcm))
                    reader = jobs.create_task(self.read_stream(relay, radio, http))
                data = reader.result()
                self.assertEqual(requests.await_count, 1)
                self.assertEqual(relay.stats.started, 1)
                self.assertEqual(relay.stats.trim_changes, len(STEPS))
                self.assertEqual(relay.stats.received, DURATION_MS // 25)
                for key in ("late", "overflow", "unsynced", "clears", "errors"):
                    self.assertEqual(getattr(relay.stats, key), 0, key)
                self.assertEqual(radio.state, "STOPPED")
                for action in ("SetAVTransportURI", "Play", "Stop"):
                    self.assertEqual(radio.actions.count(action), 1, action)
        # The source timeline stays continuous and the client delay stays fixed.
        self.assertEqual(client.output_delay_ms, 480)
        self.assertEqual(len(received), DURATION_MS // 25)
        self.assertEqual([ts - received[0][0] for ts, _ in received],
                         list(range(0, DURATION_MS * 1000, 25000)))
        self.assertTrue(b"".join(chunk for _, chunk in received) == pcm)
        # A trim may move the source samples but never the encoder timeline,
        # including the blocks that crossfade between two positions.
        frames = 0
        for ts, count in rendered:
            self.assertEqual(ts - received[0][0], frames * 1_000_000 // 48000)
            frames += count
        self.assertEqual(frames, DURATION_MS * FRAMES_MS)
        return pcm, data

    async def test_live_l16(self):
        pcm, wire = await self.exercise("l16")
        words = array("h", wire)
        words.byteswap()  # HTTP L16 is big endian, Sendspin PCM is little endian.
        decoded = words.tobytes()
        self.assertEqual(len(decoded), len(pcm))
        for ms, advance in PROBES:
            with self.subTest(ms=ms, advance=advance):
                start = (ms - 30) * FRAMES_MS * 4
                window = decoded[start:start + 60 * FRAMES_MS * 4]
                # Positive trim means the source is further along at the same
                # HTTP sample position. Check both channels, not a byte count.
                self.assertEqual(pcm.find(window) - start, advance * FRAMES_MS * 4)

    async def test_live_mp3(self):
        _, wire = await self.exercise("mp3")
        self.assertEqual(len(wire) % 960, 0)
        decoder = av.CodecContext.create("mp3", "r")
        samples = array("h")
        for pos in range(0, len(wire), 960):
            packet = wire[pos:pos + 960]
            self.assertEqual(packet[:3], b"\xff\xfb\xe4")
            for frame in decoder.decode(av.Packet(packet)):
                self.assertEqual((frame.sample_rate, frame.samples, frame.format.name),
                                 (48000, 1152, "s16p"))
                samples.extend(memoryview(frame.planes[0]).cast("h")[:frame.samples])
        for ms, advance in PROBES:
            with self.subTest(ms=ms, advance=advance):
                nominal = ms * FRAMES_MS + 1105  # raw LAME + decoder delay
                radius = 20 * FRAMES_MS
                peak = max(range(nominal - radius, nominal + radius), key=lambda i: abs(samples[i]))
                self.assertGreater(abs(samples[peak]), 14000)
                self.assertEqual(nominal - peak, advance * FRAMES_MS)
