"""Numerical, offline timing tests. No wall-clock waits, IO, or audio devices."""
import json
import struct
import unittest

from blockaudio import Record
from directclock import DirectClock, MIN_LEAD_US


RAW = 8_882_123_456_789_000
SERVER = 52_400_000_000
SECOND = 1_000_000
QUIET = bytes(1200 * 8)


def feed(clock, t, pcm=QUIET, *, lead=SECOND, live=0, timed=True, gap=False,
         jitter=0, flush=False, stop=False):
    """t is the exact intended play time without offset, relative to SERVER."""
    at = t + clock.requested_ms * 1000
    arrival = at - lead + jitter
    # Deliberately use unrelated epochs; timestamps only correspond in pairs.
    raw = RAW + arrival * 1000
    stamp = RAW + at * 1000 if timed else None
    record = Record(pcm, stamp, 0, flush, stop, 0, gap)
    return clock.feed(record, raw, SERVER + arrival, live_ms=live)


class DirectClockTest(unittest.TestCase):
    def test_fragmentation_epoch_format_stereo_and_independent_streams(self):
        a = DirectClock(-200, 80)
        b = DirectClock(0, -10)
        levels = [(-2147483648, 2147483647), (0x1234ffff, -1), (0, 0)]
        raw = b"".join(struct.pack("<ii", *p) for p in levels) * 4000
        expected = b"".join(struct.pack("<hh", x >> 16, y >> 16) for x,y in levels) * 400
        frames, left, right = 0, [], []
        for n in [383, 384, 333, 100, 1, 3599, 7200]:
            pcm = raw[frames*8:(frames+n)*8]
            t = round(frames * SECOND / 48000)
            left.extend(feed(a, t, pcm, jitter=frames % 22971))
            right.extend(feed(b, t, pcm, jitter=frames % 37003))
            frames += n
        for result, offset in ((left, 80000), (right, -10000)):
            self.assertEqual(len(result), 10)
            for i, (start, data) in enumerate(result):
                self.assertEqual(start, SERVER + offset + i*25000)
                self.assertEqual(data, expected)
        self.assertTrue(a.stats()["locked"])
        self.assertEqual(a.stats()["frame_adjustment"], 0)
        json.dumps(a.stats(), allow_nan=False)

    def test_delayed_start_never_anchors_to_arrival(self):
        for request in (-200, 0):
            for base, live, delay in ((-10, 90, 223500), (80, 0, 31920)):
                c = DirectClock(request, base)
                out = []
                for i in range(100):
                    t = i * 8000
                    out += feed(c, t, bytes(384*8), jitter=max(0, delay-t), live=live)
                self.assertEqual([start for start, _ in out],
                                 [SERVER+80000+i*25000 for i in range(32)])
                self.assertEqual(c.stats()["block_discards"], 0)

    def test_untimed_leadin_short_and_long_anchor_loss(self):
        c = DirectClock(0, 0)
        self.assertFalse(feed(c, -500000, bytes(48000 * 8), timed=False))
        self.assertEqual(feed(c, 0)[0][0], SERVER)
        for i in range(1,5):
            self.assertEqual(feed(c, i*25000, timed=False)[0][0], SERVER + i*25000)
        self.assertFalse(feed(c, 125000, timed=False))
        self.assertFalse(c.stats()["locked"])
        self.assertEqual(c.stats()["resyncs"], 1)
        self.assertEqual(feed(c, 150000)[0][0], SERVER + 150000)

    def test_no_stale_backlog(self):
        c = DirectClock(0, 0)
        self.assertFalse(feed(c, 0, lead=-300000))
        self.assertFalse(feed(c, 25000, lead=MIN_LEAD_US-1))
        self.assertFalse(feed(c, 50000, b"\x7f" * 800, lead=MIN_LEAD_US))
        self.assertFalse(feed(c, 52083, lead=-100000))
        self.assertEqual(feed(c, 500000), [(SERVER + 500000, bytes(4800))])
        self.assertGreaterEqual(c.stats()["late_blocks"], 3)
        self.assertFalse(feed(c, 9_000_000, lead=8_000_000))

    def test_explicit_and_implicit_boundaries_reset_pending_bytes(self):
        for flag in ["flush", "stop", "gap", "jump", "reverse"]:
            c = DirectClock(-200, 15)
            feed(c, 0, b"\xff" * 4000)
            if flag in ("flush", "stop"):
                self.assertFalse(feed(c, 10000, b"", **{flag:True}))
            at = {"jump":500000, "reverse":-25000}.get(flag, 10417)
            self.assertEqual(feed(c, at, gap=flag=="gap"), [(SERVER + at + 15000, bytes(4800))])
            self.assertEqual(c.stats()["resyncs"], 1)
            c.reset()
            self.assertEqual(c.stats(), DirectClock(-200,15).stats())
        with self.assertRaises(ValueError):
            feed(c, 0, b"\x00")

    def test_live_and_saved_trim_no_repeated_sections_or_time_gaps(self):
        c = DirectClock(0, 0)
        out = []
        for i in range(25):
            # Strictly increasing left counter and mirrored right channel.
            pcm = b"".join(struct.pack("<ii", j<<16, -j<<16)
                           for j in range(1200*i, 1200*(i+1)))
            if i == 14:
                c.offset_ms = -1
            out.extend(feed(c, i*25000, pcm, live=8 if 2 <= i < 14 else 0))
            if i == 13:
                self.assertEqual(c.stats()["applied_ms"], 8)
        self.assertEqual(c.stats()["applied_ms"], -1)
        self.assertEqual(c.stats()["frame_adjustment"], -48)
        self.assertEqual(c.stats()["resyncs"], 0)
        previous = -1
        for i, (stamp, data) in enumerate(out):
            self.assertEqual(stamp, SERVER + i*25000)
            self.assertEqual(len(data), 4800)
            for left,right in struct.iter_unpack("<hh", data):
                self.assertEqual(left, -right)
                self.assertIn(left - previous, (0,1,2))
                previous = left

    def test_ninety_ms_live_then_return(self):
        c = DirectClock(-200, -10)
        results = []
        for i in range(250):
            results.extend(feed(c, i*25000, live=90 if 10 <= i < 130 else 0))
            if i == 129:
                self.assertEqual(c.stats()["applied_ms"], 80)
                self.assertEqual(c.stats()["frame_adjustment"], 4320)
        self.assertEqual(c.stats()["applied_ms"], -10)
        self.assertEqual(c.stats()["frame_adjustment"], 0)
        self.assertEqual([x for x,_ in results], [SERVER-10000+i*25000 for i in range(250)])

    def test_two_minute_clock_drift_both_directions(self):
        for ppm in (150, -150):
            c = DirectClock(-200, 0)
            count = 0
            for i in range(4800):
                t = round(i * 25000 * (1 + ppm/SECOND))
                for start, data in feed(c, t, jitter=i*513 % 12000):
                    self.assertEqual(start, SERVER + count*25000)
                    self.assertEqual(len(data), 4800)
                    count += 1
            stats = c.stats()
            self.assertEqual(stats["resyncs"], 0)
            self.assertTrue(stats["locked"])
            self.assertLess(abs(stats["error_ms"]), .1)
            self.assertAlmostEqual(stats["frame_adjustment"], 120*48000*ppm/SECOND, delta=4)


if __name__ == "__main__":
    unittest.main()
