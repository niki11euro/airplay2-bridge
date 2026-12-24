"""Local test vectors follow Shairport Sync 5.9 audio_blockaudio.c:45–115."""
import random
import sys
import unittest

from blockaudio import BlockAudioReader, Record

FORMAT = 0x04177009
PCM = bytes(range(24))


def packet(sequence, pcm=PCM, *, flags=1, fmt=FORMAT, rtp=1234, when=1234567890123,
           size=None, version=1, length=40, reserved=0):
    # Independent reference serializer using the C offsets, native unsigned
    # writes and bitwise CRC. No parser layouts, masks or zlib calls shared.
    h = bytearray(40)
    h[:4] = b"SSBA"

    def put(offset, n, value):
        h[offset:offset+n] = value.to_bytes(n, sys.byteorder)

    put(4, 2, version)
    put(6, 2, length)
    put(8, 4, len(pcm) if size is None else size)
    put(12, 4, sequence)
    put(20, 2, flags)
    put(22, 2, reserved)
    put(24, 4, fmt)
    if flags & 1:
        put(28, 4, rtp)
        put(32, 8, when)
    crc = 0xffffffff
    for byte in h:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ (0xedb88320 if crc & 1 else 0)
    put(16, 4, crc ^ 0xffffffff)
    return bytes(h) + pcm


class BlockAudioTest(unittest.TestCase):
    def setUp(self):
        self.reader = BlockAudioReader()

    def test_native_headers_all_split_points(self):
        wire = (packet(11, b"", flags=2, fmt=0) + packet(12, flags=0) +
                packet(13, rtp=0xffffffff, when=2**64-1) + packet(14, when=0, rtp=0) +
                packet(15, b"", flags=4) + packet(16, b"", flags=6))
        expected = [
            Record(b"", None, 0, True, False, 11, False),
            Record(PCM, None, 0, False, False, 12, False),
            Record(PCM, 2**64-1, 0xffffffff, False, False, 13, False),
            Record(PCM, 0, 0, False, False, 14, False),
            Record(b"", None, 0, False, True, 15, False),
            Record(b"", None, 0, True, True, 16, False),
        ]
        for n in range(len(wire) + 1):
            self.reader.reset()
            self.assertEqual(self.reader.feed(wire[:n]) + self.reader.feed(wire[n:]), expected, n)
        self.reader.reset()
        self.assertEqual([r for b in wire for r in self.reader.feed(bytes([b]))], expected)

    def test_sequence_gap_duplicate_rollover_and_restart(self):
        seqs = [0xfffffffe, 0xffffffff, 0, 2, 2, 3, 0, 1]
        records = self.reader.feed(b"".join(packet(s) for s in seqs))
        self.assertEqual([r.discontinuity for r in records],
                         [False,False,False,True,True,False,True,False])
        self.assertEqual(self.reader.feed(packet(2)[:-1]), [])
        self.reader.reset()
        self.assertFalse(self.reader.feed(packet(97))[0].discontinuity)

    def test_corrupt_headers_and_junk_resynchronize(self):
        damaged = bytearray(packet(40, fmt=3))
        damaged[16] ^= 0x10  # wrong CRC must never be treated as a format change
        for bad in [damaged, b"junkSSB", packet(40, size=0xfffffff8), packet(40, size=15),
                    packet(40, flags=3), packet(40, reserved=1), packet(40, version=2),
                    packet(40, length=0), packet(40, b"", flags=1), packet(40, flags=8)]:
            self.reader.reset()
            records = self.reader.feed(bad + packet(41) + packet(42))
            self.assertEqual([(r.sequence, r.discontinuity) for r in records],
                             [(41,True), (42,False)])

    def test_partial_record_new_header_inside_or_overlapping_payload(self):
        # No FIFO EOF if the bridge also owns a writer. Missing even a single
        # byte must not allow the next header into the forwarded PCM.
        original = packet(1)
        recovery = packet(2) + packet(3, b"", flags=4)
        for n in range(1, len(original)):
            self.reader.reset()
            self.assertEqual(self.reader.feed(original[:n]), [])
            result = [r for b in recovery for r in self.reader.feed(bytes([b]))]
            self.assertEqual([(r.sequence, r.discontinuity) for r in result],
                             [(2,True), (3,False)], n)
            self.assertEqual(result[0].pcm, PCM)

    def test_magic_inside_pcm_needs_valid_header_crc(self):
        wrong_crc = bytearray(packet(482))
        wrong_crc[18] ^= 1
        for suffix in [b"SSBA", b"SSB", b"SS", b"S", b""]:
            pcm = bytes(wrong_crc) + suffix.rjust(8, b"\0")
            wire = packet(1, pcm) + packet(2, b"", flags=6)
            self.reader.reset()
            out = [r for b in wire for r in self.reader.feed(bytes([b]))]
            self.assertEqual(out[0].pcm, pcm)
            self.assertEqual(len(out), 2)
            self.assertFalse(any(r.discontinuity for r in out))

    def test_format_mismatch_raises_before_audio_and_resets(self):
        for fmt in [0, FORMAT-6, FORMAT+1, FORMAT-(1<<25), FORMAT-(1950<<6)]:
            with self.assertRaisesRegex(ValueError, "48000 Hz stereo S32_LE"):
                self.reader.feed(packet(3, fmt=fmt)[:40])
            self.assertFalse(self.reader.feed(packet(13))[0].discontinuity)

    def test_fragmented_large_leadin_and_many_buffered_blocks(self):
        rng = random.Random(999)
        blocks = [bytes(2 * 48000 * 8)] + [rng.randbytes(8 * rng.randrange(1, 1040))
                                         for _ in range(250)]
        wire = b"".join(packet(i, pcm, flags=int(i != 0)) for i, pcm in enumerate(blocks))
        out = []
        cursor = 0
        while cursor < len(wire):
            n = rng.randrange(1, 65537)
            out.extend(self.reader.feed(wire[cursor:cursor+n]))
            cursor += n
        self.assertEqual([r.pcm for r in out], blocks)
        self.assertFalse(any(r.discontinuity for r in out))
        self.assertIsNone(out[0].play_ns)


if __name__ == "__main__":
    unittest.main()
