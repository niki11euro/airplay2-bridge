"""Local synthetic PCM only. No Home Assistant instance or speakers required."""
import asyncio
import heapq
import itertools
import unittest
from unittest.mock import patch

from timeline import CAPACITY, FRAME, QUANTUM, RATE, RESERVE_MS, Timeline


class Clock:
    """Monotonic asyncio clock with explicit control of delayed callbacks."""
    def __init__(self):
        self.pending = []
        self.ids = itertools.count()
        self.now = 0.

    def time(self):
        return self.now

    def call_at(self, due, fn):
        handle = asyncio.TimerHandle(due, fn, (), self)
        heapq.heappush(self.pending, (due, next(self.ids), handle, fn))
        return handle

    def _timer_handle_cancelled(self, _handle):
        pass

    def get_debug(self):
        return False

    def until(self, t):
        assert t >= self.now
        while self.pending and self.pending[0][0] <= t:
            due, _, handle, fn = heapq.heappop(self.pending)
            self.now = max(self.now, due)
            if not handle.cancelled():
                fn()
        self.now = t


class TimelineTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.enterContext(patch("timeline.asyncio.get_running_loop", return_value=self.clock))
        self.output = []
        self.stream = Timeline(lambda data: self.output.append((self.clock.now, data)))

    def feed(self, t, data):
        self.clock.until(t)
        self.stream.feed(data)

    def audio(self):
        return b"".join(data for _, data in self.output)

    def test_exact_pacing_on_32ms_reads_and_short_tail(self):
        pcm = bytes(range(256)) * (4 * QUANTUM // 256)
        self.feed(0, pcm)
        self.clock.until(.015)
        self.assertEqual(self.output, [])
        self.feed(.032, pcm)
        self.feed(.064, pcm[:FRAME])
        self.clock.until(.1)
        self.assertEqual(self.audio(), pcm + pcm + pcm[:FRAME])
        for i, (sent, _) in enumerate(self.output):
            self.assertAlmostEqual(sent, RESERVE_MS / 1000 + i * .008, places=6)
        self.assertEqual(self.stream.stats()["buffered_ms"], 0.)
        self.assertFalse(self.clock.pending)

    def test_stable_stream_tracks_frame_count_not_callback_count(self):
        frames = 0
        for i in range(600):
            count = (383, 384, 352, 471)[i % 4]
            self.feed(frames / 48000, bytes(count * FRAME))
            frames += count
        state = self.stream.stats()
        self.assertTrue(state["locked"])
        self.assertEqual((state["error_ms"], state["resyncs"]), (0., 0))
        self.clock.until(frames / 48000 + .02)
        self.assertEqual(len(self.audio()), frames * FRAME)
        written = 0
        for sent, data in self.output:
            self.assertAlmostEqual(sent, written / RATE + .016, places=5)
            written += len(data)

    def test_start_jitter_and_silence_burst_converge(self):
        # Equal ongoing 8-ms streams with different lead-in and launch jitter.
        launch = [0, 3, 10]
        for extra in launch:
            with self.subTest(extra=extra):
                start = self.clock.now + 1
                self.stream.reset()
                self.output.clear()
                block = bytes(QUANTUM)
                for _ in range(extra):
                    self.feed(start, block)
                self.feed(start + .006, block)
                for n in range(1, 700):
                    jitter = [.0, .003, .005, .006, .002][n % 5]
                    self.feed(start + .008*n + jitter, block)
                self.assertTrue(self.stream.stats()["locked"])
                self.clock.until(start + 5.7)
                written = -extra * QUANTUM
                for sent, data in self.output:
                    if written >= RATE:
                        self.assertAlmostEqual(sent-start, written/RATE+.016, delta=.0001)
                    written += len(data)
                self.assertEqual(written, 700 * QUANTUM)

    def test_clock_skew_is_followed_in_both_directions(self):
        for rate in (.9995, 1.0005):
            with self.subTest(rate=rate):
                start = self.clock.now
                self.stream.reset()
                self.output.clear()
                interval = .008 * rate
                for n in range(3000):
                    self.feed(start + interval * n, bytes(QUANTUM))
                self.assertTrue(self.stream.stats()["locked"])
                self.assertEqual(self.stream.stats()["resyncs"], 0)
                self.clock.until(start + interval*3000 + .05)
                self.assertEqual(len(self.output), 3000)
                self.assertAlmostEqual(self.output[-1][0]-start, 2999*interval+.016, delta=.0015)

    def test_meter_can_follow_a_continuous_clock_during_phase_correction(self):
        for i in range(600):
            self.feed(i*.008 + (.006 if i >= 400 else 0.), bytes(QUANTUM))
        state = self.stream.stats()
        self.assertTrue(state["clock_ready"])
        self.assertFalse(state["locked"])
        self.assertGreater(state["error_ms"],2)
        self.assertEqual(state["resyncs"],0)
        self.clock.until(5.)
        self.assertFalse(self.stream.stats()["clock_ready"])
        self.feed(5.1, bytes(QUANTUM))
        self.assertEqual(self.stream.stats()["resyncs"],1)
        self.assertFalse(self.stream.stats()["clock_ready"])

    def test_one_late_delivery_does_not_change_phase(self):
        block = bytes(QUANTUM)
        for i in range(1000):
            self.feed(max(i * .008, 4.075) if i >= 500 else i * .008, block)
        self.assertTrue(self.stream.stats()["locked"])
        self.assertEqual(self.stream.stats()["resyncs"], 0)
        self.clock.until(8.1)
        self.assertEqual(len(self.audio()), 1000 * QUANTUM)
        self.assertAlmostEqual(self.output[-1][0], 999*.008 + .016, places=5)
        self.clock.until(9.)
        self.assertFalse(self.stream.stats()["locked"])

    def test_reset_cancels_pending_audio(self):
        self.feed(0, b'x' * QUANTUM)
        self.stream.reset()
        self.feed(.002, b'y' * QUANTUM)
        self.clock.until(.1)
        self.assertEqual(self.audio(), b'y' * QUANTUM)
        self.stream.reset()
        self.assertFalse(self.stream.stats()["locked"])
        self.assertEqual(self.stream.stats()["resyncs"], 0)
        self.assertEqual(self.stream.stats()["buffered_ms"], 0)

    def test_long_gap_starts_afresh(self):
        self.feed(0, b'x' * QUANTUM)
        self.clock.now = .51  # deliberately starve the callback
        self.stream.feed(b'y' * QUANTUM)
        self.clock.until(.6)
        self.assertEqual(self.audio(), b'y' * QUANTUM)
        self.assertEqual(self.stream.stats()["resyncs"], 1)
        self.assertAlmostEqual(self.output[0][0], .526)

    def test_stalled_clock_resumes_with_timer_before_read(self):
        self.feed(0, b'x' * QUANTUM)
        self.clock.now = .51
        self.feed(.52, b'y' * QUANTUM)
        self.clock.until(.6)
        self.assertEqual(self.audio(), b'y' * QUANTUM)
        self.assertEqual(self.stream.stats()["resyncs"], 1)
        self.assertAlmostEqual(self.output[0][0], .536)

    def test_limited_reserve_for_lower_offset_boundary(self):
        output = []
        stream = Timeline(lambda raw: output.append(self.clock.now), reserve_ms=3)
        stream.feed(bytes(QUANTUM))
        self.clock.until(.02)
        self.assertEqual(output, [.003])

    def test_flood_bounded_and_lossless(self):
        blocks = [bytes([i]) * (4 * QUANTUM) for i in range(120)]
        blocks.append(bytes(CAPACITY + FRAME))
        for data in blocks:
            self.stream.feed(data)
            self.assertLessEqual(self.stream.stats()["buffered_ms"], 96)
        self.clock.until(1.)
        self.assertEqual(self.audio(), b''.join(blocks))
        self.assertFalse(self.clock.pending)
        self.assertGreater(self.stream.stats()["resyncs"], 0)

    def test_bypass_and_invalid_frames(self):
        out = []
        direct = Timeline(out.append, reserve_ms=0)
        direct.feed(b"abcd")
        self.assertEqual(out, [b"abcd"])
        self.assertFalse(self.clock.pending)
        with self.assertRaises(ValueError):
            self.stream.feed(b"abcd")
        for v in [-1, RESERVE_MS + 1]:
            with self.assertRaises(ValueError):
                Timeline(out.append, reserve_ms=v)


class LiveLoopTest(unittest.IsolatedAsyncioTestCase):
    async def test_real_loop_independent_streams(self):
        sent = []
        event = asyncio.Event()
        a = Timeline(sent.append)
        b = Timeline(lambda raw: (sent.append(raw), event.set()))
        a.feed(b'1' * FRAME)
        b.feed(b'2' * FRAME)
        a.reset()
        await asyncio.wait_for(event.wait(), 1)
        self.assertEqual(sent, [b'2' * FRAME])
        self.assertEqual(b.stats()["buffered_ms"], 0)
