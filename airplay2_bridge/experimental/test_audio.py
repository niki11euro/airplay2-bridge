"""Offline tests of the exact payloads submitted to a DLNA renderer."""

from itertools import cycle
import random
import struct
import unittest

import av

from experimental.audio import Packetizer


_START = 2**53 + 37  # expose accidental conversion of server timestamps to float


def _time(samples):
    return _START + samples * 1_000_000 // 48_000


def _packetize(codec, pcm, chunks, jitter=(0,)):
    packetizer = Packetizer(codec)
    pos = 0
    result = []
    for count, noise in zip(cycle(chunks), cycle(jitter)):
        if pos * 4 >= len(pcm):
            break
        data = pcm[pos * 4:(pos + count) * 4]
        result.extend(packetizer.feed(_time(pos) + noise, data))
        pos += count
    result.extend(packetizer.finish())
    return result


class TestAudio(unittest.TestCase):
    def test_l16_payload_and_clock(self):
        pcm = struct.pack("<hh", 0x1234, -2) * 96_037
        packets = _packetize("l16", pcm, (1, 49, 479, 480, 481, 4097), (0, 1999, -2000))
        pos = 0
        for timestamp, data in packets:
            self.assertEqual(timestamp, _time(pos))
            self.assertIsInstance(data, bytes)
            self.assertTrue(0 < len(data) <= 480 * 4)
            self.assertEqual(len(data) % 4, 0)
            pos += len(data) // 4
        self.assertEqual(b"".join(data for _, data in packets), b"\x12\x34\xff\xfe" * 96_037)

    def test_mp3_frames_and_clock(self):
        pcm = random.Random(42).randbytes(4 * 96_037)
        packets = _packetize("mp3", pcm, (1, 481, 5, 1440, 2713), (0, 2000, -1999))
        self.assertEqual(packets, _packetize("mp3", pcm, (96_037,)))
        self.assertGreater(len(packets), 83)
        for i, (timestamp, data) in enumerate(packets):
            self.assertEqual(timestamp, _time(-1105 + i * 1152))
            self.assertEqual(len(data), 960)
            # MPEG-1 Layer III, no CRC, 320 kbit/s, 48 kHz, stereo.
            self.assertEqual(data[:3], b"\xff\xfb\xe4")
            self.assertNotEqual(data[3] >> 6, 3)
            # main_data_begin is the first 9 bits of MPEG-1 side information.
            self.assertEqual(int.from_bytes(data[4:6], "big") >> 7, 0)

    def test_decoded_mp3_impulses_land_at_server_time(self):
        pcm = bytearray(4000 * 4)
        struct.pack_into("<h", pcm, 512 * 4, 28_000)
        struct.pack_into("<h", pcm, 3900 * 4 + 2, -28_000)
        packets = _packetize("mp3", bytes(pcm), (127, 1, 1152))
        decoder = av.CodecContext.create("mp3", "r")
        # Reconstruct packets from bytes: DLNA does not carry skip-sample metadata.
        frames = [f for _, data in packets for f in decoder.decode(av.Packet(data))]
        self.assertEqual(len(frames), len(packets))
        for f in frames:
            self.assertEqual((f.sample_rate, f.samples, f.format.name), (48_000, 1152, "s16p"))
        for channel, index in enumerate((512, 3900)):
            samples = [v for f in frames for v in memoryview(f.planes[channel]).cast("h")[:1152]]
            peak = max(range(len(samples)), key=lambda i: abs(samples[i]))
            self.assertGreater(abs(samples[peak]), 15_000)
            frame, offset = divmod(peak, 1152)
            heard = packets[frame][0] + offset * 1_000_000 // 48_000
            self.assertLessEqual(abs(heard - _time(index)), 1)

    def test_discontinuity_discards_partial_input_and_history(self):
        for codec in ("mp3", "l16"):
            for gap in (2001, -2001, 3_000_000, -3_000_000):
                with self.subTest(codec=codec, gap=gap):
                    p = Packetizer(codec)
                    self.assertTrue(p.feed(_START, random.Random(17).randbytes(4 * 5100)))
                    # The next segment must be identical to an entirely fresh stream.
                    t = _time(5100) + gap
                    silence = bytes(4 * 4043)
                    fresh = Packetizer(codec)
                    self.assertEqual(p.feed(t, silence) + p.finish(),
                                     fresh.feed(t, silence) + fresh.finish())

    def test_empty_invalid_and_finished(self):
        with self.assertRaises(ValueError):
            Packetizer("wav")
        for codec in ("mp3", "l16"):
            p = Packetizer(codec)
            self.assertEqual(p.feed(123, b""), [])
            with self.assertRaises(ValueError):
                p.feed(123, bytes(6))
            self.assertEqual(p.finish(), [])
            self.assertEqual(p.finish(), [])
            with self.assertRaises(RuntimeError):
                p.feed(123, bytes(4))


if __name__ == "__main__":
    unittest.main()
