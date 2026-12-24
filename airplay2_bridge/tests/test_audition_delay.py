"""Offline tests with synthetic S32LE stereo data, no player or HA access."""
import itertools
import struct
import sys
import unittest
from unittest.mock import patch

from timeline import AuditionDelay, FRAME, QUANTUM


STEREO = struct.Struct("<ii")
MS = 48                         # sample frames per millisecond
FADE = 4 * MS
LOW, HIGH = -(2**31), 2**31-1


def ramp(frames, start=0):
    return b"".join(STEREO.pack(i, -i) for i in range(start, start+frames))


def pieces(delay, data, delta, sizes):
    output = []
    start = 0
    for frames in itertools.cycle(sizes):
        if start >= len(data):
            break
        block = data[start:start+frames*FRAME]
        result = delay.feed(block, delta)
        if not isinstance(result, bytes) or len(result) != len(block):
            raise AssertionError("Changed PCM type or block size")
        output.append(result)
        start += len(block)
    return b"".join(output)


class AuditionDelayTests(unittest.TestCase):
    def test_impulse_at_exact_offset_in_both_channels(self):
        for reserve, delta in [(500, 0), (500, -500), (500, 500), (40, -10),
                               (40, 10), (0, 0), (0, 20), (484, -480)]:
            with self.subTest(reserve=reserve, delta=delta):
                delay = AuditionDelay(reserve)
                signal = bytes(17*FRAME) + STEREO.pack(LOW, HIGH) + STEREO.pack(1234, -5678)
                pad = bytes((reserve+delta)*MS*FRAME)
                actual = pieces(delay, signal+pad, delta, [1, 352, 471, 384, 13])
                self.assertEqual(actual, pad+signal)

    def test_steady_path_handles_ring_wrap_and_oversized_blocks(self):
        data = ramp(30000)
        for delta in [-30, -10, 0, 20, 40]:
            with self.subTest(delta=delta):
                delay = AuditionDelay(30, 40)
                with patch.object(delay, "_blend", side_effect=AssertionError("unexpected fade")):
                    out = pieces(delay, data, delta, [3, 312, 2301, 7, 821, 4700, 384])
                offset = (30+delta)*MS*FRAME
                self.assertEqual(out, (bytes(offset)+data)[:len(data)])

    def test_later_and_earlier_reuse_history_without_repriming(self):
        delay = AuditionDelay(20, 20)
        data = ramp(20000, start=1000000)
        pos = 3421*FRAME
        pieces(delay, data[:pos], -20, [113, 127])
        previous = -20
        for delta in [20, 10, 0, -10, -20, 20, -20]:
            end = pos+791*FRAME
            actual = pieces(delay, data[pos:end], delta, [17, 1, 54, 2, 231])
            old = pos-(20+previous)*MS*FRAME
            new = pos-(20+delta)*MS*FRAME
            self.assertEqual(actual[:FRAME], data[old:old+FRAME])
            tail = (FADE-1)*FRAME
            self.assertEqual(actual[tail:], data[new+tail:new+end-pos])
            for n, (left,right) in enumerate(STEREO.iter_unpack(actual)):
                self.assertEqual(left, -right)
                self.assertGreaterEqual(left, 1000000 + n + min(old,new)//FRAME)
                self.assertLessEqual(left, 1000000 + n + max(old,new)//FRAME)
            pos, previous = end, delta

    def test_full_scale_opposite_polarity_fade_is_smooth_across_calls(self):
        delay = AuditionDelay(10, 0)
        a = STEREO.pack(LOW, HIGH)
        b = STEREO.pack(HIGH, LOW)
        delay.feed(a*480, 0)
        data = pieces(delay, b*480, -10, [1, 18, 19, 37, 3])
        frames = list(STEREO.iter_unpack(data))
        self.assertEqual(frames[0], (LOW, HIGH))
        self.assertEqual(data[(FADE-1)*FRAME:], b*(480-FADE+1))
        self.assertTrue(all(left+right == -1 for left,right in frames))
        steps = [b[0]-a[0] for a,b in zip(frames,frames[1:])]
        self.assertTrue(all(0 <= step < (HIGH-LOW)//100 for step in steps))
        self.assertLess(steps[0], steps[FADE//2]//10)

    def test_rapid_changes_finish_in_flight_fade_then_use_latest(self):
        delay = AuditionDelay(20, 20)
        data = ramp(9000, start=5000)
        pos = 2579*FRAME
        delay.feed(data[:pos], 0)
        # Alternate requests faster than one crossfade. Discard superseded
        # requests rather than accumulating transitions or resetting weights.
        output = []
        targets = itertools.cycle([20, -20, 10, -10, 0])
        for _ in range(1100):
            output.append(delay.feed(data[pos:pos+FRAME], next(targets)))
            pos += FRAME
        tail = delay.feed(data[pos:pos+1200*FRAME], -20)
        self.assertEqual(tail[2*FADE*FRAME:], data[pos+2*FADE*FRAME:pos+1200*FRAME])
        mixed = list(STEREO.iter_unpack(b"".join(output)+tail))
        self.assertEqual(len(mixed), 2300)
        self.assertTrue(all(a == -b for a,b in mixed))
        self.assertLessEqual(max(abs(b[0]-a[0]) for a,b in zip(mixed,mixed[1:])), 17)

    def test_reset_during_crossfade_erases_history_and_previous_delta(self):
        delay = AuditionDelay(30, 30)
        delay.feed(STEREO.pack(123,-456)*4000, 10)
        delay.feed(STEREO.pack(345,-678)*37, -20)
        delay.reset()
        self.assertEqual(delay.feed(bytes(60*MS*FRAME), 30), bytes(60*MS*FRAME))
        delay.reset()
        self.assertEqual(delay.feed(b"", 30), b"")
        data = ramp(500)
        self.assertEqual(delay.feed(data, -30), data)

    def test_fixed_history_allocation_over_long_stream_and_large_burst(self):
        delay = AuditionDelay(500)
        history = delay._history
        allocated = sys.getsizeof(history)
        self.assertEqual(len(history), 1000*MS*FRAME)
        block = bytes(QUANTUM)
        for _ in range(2500):
            self.assertEqual(len(delay.feed(block, 0)), len(block))
        big = bytes(3*len(history)+FRAME)
        self.assertEqual(len(delay.feed(big, 500)), len(big))
        self.assertIs(delay._history, history)
        self.assertEqual(sys.getsizeof(history), allocated)
        direct = AuditionDelay(0, 0)
        self.assertEqual(direct.feed(block, 0), block)
        self.assertFalse(direct._history)

    def test_reject_invalid_steps_or_alignment_without_advancing_audio(self):
        for args in [(-1,), (0, -1), (10.0,), (False,), (10, "20")]:
            with self.assertRaises(ValueError):
                AuditionDelay(*args)
        delay = AuditionDelay(10, 20)
        data = ramp(10*MS, 1)
        delay.feed(data, 0)
        for delta in [1, -1, 30, -20, True, 10., None]:
            with self.assertRaises(ValueError):
                delay.feed(bytes(FRAME), delta)
        with self.assertRaises(ValueError):
            delay.feed(bytes(FRAME-1), 0)
        self.assertEqual(delay.feed(bytes(len(data)), 0), data)
