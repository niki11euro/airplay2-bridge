"""Numerical FIFO and timing tests. No playback and no HA or network access."""
import asyncio
import os
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

import bridge
from blockaudio import Record
from blockclock import BlockClock, adjust, NS
from buffer_guard import BufferGuard
from receiver import Receiver
from test_timeline import Clock
from test_blockaudio import packet
from test_receiver import metadata

EPOCH = 892_050_123_456_000
FRAMESET = bytes(384 * 8)
FLAGS = dict(adaptive_timing=True, buffer_correction=True, buffer_diagnostics=False)


def block(i, intended=None, data=FRAMESET):
    return Record(data, None if intended is None else EPOCH + round(intended*NS),
                  (0xffffff00 + i*352) & 0xFFFFFFFF, False, False, i, False)


class Scheduling(unittest.TestCase):
    def setUp(self):
        self.loop = Clock()
        self.enterContext(patch('blockclock.asyncio.get_running_loop', return_value=self.loop))
        self.enterContext(patch('blockclock.raw_ns', side_effect=lambda: EPOCH + round(self.loop.now*NS)))
        self.events = []
        self.guard = BufferGuard("test")
        self.invalid = Mock()
        self.clock = BlockClock(lambda data: self.events.append((self.loop.now, len(data))),
                                16, self.guard, self.invalid)

    def test_jitter_absolute_deadline_and_rollover(self):
        for i in range(500):
            self.loop.until(i*.008 + (i % 7) * .001)
            self.clock.feed(block(i, 1 + .008*i))
        self.loop.until(4.03)
        self.assertEqual(len(self.events), 500)
        for i,(sent, size) in enumerate(self.events):
            self.assertAlmostEqual(sent, .016+i*.008, places=6)
            self.assertEqual(size, len(FRAMESET))
        self.assertTrue(self.clock.stats()["locked"])
        self.assertEqual(self.clock.breaks, 0)
        self.loop.until(4.5)
        self.assertFalse(self.clock.stats()["clock_ready"])

    def test_epoch_and_long_drift_in_both_directions(self):
        for drift in (-75, 75):
            self.clock.reset()
            self.events.clear()
            base = self.loop.time()
            for i in range(7500):
                t = base + i*.008*(1+drift/1e6)
                self.loop.until(t)
                self.clock.feed(block(i, t+1))
            self.loop.until(base+60.03)
            self.assertEqual(len(self.events), 7500)
            self.assertLessEqual(abs(self.clock.corrected - drift*60*.048), 13)
            self.assertEqual(self.clock.discards, 0)
            self.assertTrue(self.clock.stats()['locked'])
            self.assertLess(abs(self.clock.stats()['error_ms']), .27)
            self.assertEqual(self.clock.breaks, 0)

    def test_jump_and_missing_anchor_remain_visible_to_measurement(self):
        for i in range(150):
            t = i*.008 + (.020 if i >= 50 else 0)
            self.loop.until(t)
            self.clock.feed(block(i, None if i == 100 else t + 1))
            if i in (50,100):
                self.assertFalse(self.clock.stats()['clock_ready'])
        self.assertTrue(self.clock.stats()['locked'])
        self.assertEqual(self.clock.stats()['resyncs'], 2)

    def test_unanchored_start_and_stalled_reader(self):
        self.clock.feed(block(0, None, bytes(384000)))
        self.assertEqual(self.events, [])
        self.clock.feed(block(1, 1))
        self.loop.now = .220
        self.loop.until(.221)
        self.assertEqual(self.events, [])
        self.assertEqual(self.guard.trimmed, len(FRAMESET))
        self.clock.feed(block(2, 1.01))
        self.clock.feed(block(3, 1000000.))
        self.assertEqual(self.clock.discards, 3)
        self.loop.until(.260)
        self.assertFalse(self.events)
        self.assertFalse(self.clock.stats()['locked'])

    def test_flush_cancels_pending_and_lost_header(self):
        self.clock.feed(block(0, 1))
        self.clock.boundary(True)
        self.loop.until(.020)
        self.assertFalse(self.events)
        self.assertEqual(self.clock.holes, 1)
        self.assertEqual(self.clock.breaks, 1)
        self.clock.reset()
        self.assertEqual(self.clock.holes, 0)

    def test_frame_adjustments_keep_stereo_full_scale(self):
        for step in (1, -1):
            frame = bytes.fromhex("ffffff7f00000080")
            self.assertEqual(adjust(frame*384, step), frame*(384+step))

    def test_real_room_paths_do_not_apply_offsets_twice(self):
        for key, offset, extra in (("echo", -10, 320), ("radio", -600, 280)):
            with patch.object(bridge, 'Output', return_value=Mock(drops=0, last=None)):
                room = bridge.Room(key, dict(name=key, latency_ms=offset, entity='media_player.'+key,
                                               provider='vban_receiver--'+key), Mock(), Mock(),
                                   blockaudio=True)
            room.configure(FLAGS)
            room.event("start", None)
            state = room.snapshot()
            self.assertEqual(state["requested_ms"], offset - extra - 16)
            self.assertTrue(state["blockaudio"])
            seen = []
            room.output.send.side_effect = lambda data: seen.append((self.loop.time(), data))
            base = self.loop.time()
            room.block(block(0, None, bytes(384000)))
            self.assertFalse(seen)
            # Known air presentation at base + 2 s. Shairport already includes requested_ms.
            first = base + 2 + state["requested_ms"]/1000
            mark = bytes([1])*8
            for i in range(61):
                self.loop.until(first-1 + i*.008)
                room.rx.on_block(block(i, first + i*.008,
                                       mark + FRAMESET[8:] if i == 0 else FRAMESET))
            self.loop.until(first-.480)
            times = [t for t, data in seen if data.startswith(mark)]
            self.assertEqual(len(times), 1)
            self.assertAlmostEqual(times[0], base + 1 + offset/1000, places=6)
            self.assertEqual(room.snapshot()["timed_blocks"],61)
            self.assertTrue(room.snapshot()["locked"])
            room.set_listen(10, owner='b'*32)
            room.rx.on_block(Record(b'', None, 0, True, True, 62, False))
            self.assertFalse(room.snapshot()["listening"])
            self.assertFalse(room.snapshot()["locked"])
            self.assertEqual(room.snapshot()["buffered_ms"], 0)
            room.event("stop",None)

    def test_legacy_switch_uses_plain_reader(self):
        with patch.object(bridge, "Output"):
            for allow, adaptive in ((True, False),(False, True)):
                r=bridge.Room('echo',dict(name='Echo',latency_ms=-10,entity='media_player.echo',
                               provider='vban_receiver--echo'),Mock(),Mock(),blockaudio=allow)
                r.configure(dict(FLAGS,adaptive_timing=adaptive))
                self.assertIsNone(r.rx.on_block)
                self.assertFalse(r.snapshot()['blockaudio'])


class Worker(unittest.IsolatedAsyncioTestCase):
    async def test_real_fifo_no_ssba_header_in_pcm(self):
        rx = Receiver("DigitRadio",7594,-600,Mock(),Mock())
        records = []
        rx.on_block = records.append
        rx.listen_reserve, rx.advance_ms = 280,16
        async def fake(*args, **kwargs):
            path = Path(args[2])
            cfg = path.read_text()
            self.assertIn('output_backend = "blockaudio";',cfg)
            self.assertIn('\nblockaudio =',cfg)
            self.assertIn('audio_backend_latency_offset_in_seconds = -0.896;',cfg)
            self.assertIn('output_rate = 48000;',cfg)
            self.assertIn('remote_pipe_name',cfg)
            rx._proc = Mock(returncode=None)
            rx._metadata(metadata("abeg"))
            rx._ready.set()
            with (path.parent/'audio').open('wb',buffering=0) as writer:
                wire = packet(1, FRAMESET) + packet(2,b'',flags=6)
                writer.write(wire[:15])
                await asyncio.sleep(.005)
                writer.write(wire[15:])
        try:
            with patch.object(rx,'_spawn',side_effect=fake):
                await rx.start()
                async with asyncio.timeout(1):
                    while len(records)<2:
                        await asyncio.sleep(.002)
            self.assertEqual(records[0].pcm, FRAMESET)
            self.assertTrue(records[1].stop and records[1].flush)
            rx.on_pcm.assert_not_called()
        finally:
            rx._proc = None
            await rx.stop()

    async def test_guard_does_not_splice_binary_headers(self):
        rd, wr = os.pipe()
        try:
            guard = BufferGuard("framed")
            with patch.object(guard, "_measure",return_value=7680):
                data = packet(1,FRAMESET)
                os.write(wr,data)
                self.assertEqual(guard.read(rd,True,framed=True),data)
                self.assertEqual(guard.trims,0)
        finally:
            os.close(rd)
            os.close(wr)
