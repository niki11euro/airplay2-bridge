"""Verify the VBAN wire format without sockets or an aiovban dependency."""
from directnetwork import LOOPBACK
import struct
import unittest
from unittest.mock import patch

import vban


class OutputTest(unittest.TestCase):
    def setUp(self):
        factory = self.enterContext(patch.object(vban.socket, "socket"))
        self.udp = factory.return_value
        self.output = vban.Output("Echo", 6981)
        self.addCleanup(self.output.close)

    def test_wire_format(self):
        self.udp.bind.assert_called_once_with((LOOPBACK, 0))
        pcm = struct.pack("<ii", -2147483648, 2147483647) * 128
        self.output.send(pcm)
        # Audio at 48 kHz, 128 frames, stereo, signed 32-bit PCM.
        header = b"VBAN\x03\x7f\x01\x03" + b"Echo".ljust(16, b"\0") + bytes(4)
        self.udp.sendto.assert_called_once_with(header + pcm, (LOOPBACK, 6981))

    def test_partial_frames_and_multiple_packets(self):
        pcm = bytes(range(251)) * 17
        self.output.send(pcm[:1])
        self.output.send(pcm[1:1023])
        self.output.send(b"")
        self.udp.sendto.assert_not_called()
        self.output.send(pcm[1023:1024])
        self.udp.sendto.assert_called_once()
        self.output.send(pcm[1024:4095])
        self.assertEqual(self.udp.sendto.call_count, 3)
        self.output.send(pcm[4095:4096])
        packets = [call.args[0] for call in self.udp.sendto.call_args_list]
        self.assertEqual([len(packet) for packet in packets], [1052] * 4)
        self.assertEqual(b"".join(packet[28:] for packet in packets), pcm[:4096])
        self.assertEqual([int.from_bytes(p[24:28], "little") for p in packets], list(range(4)))

    def test_sequence_wraps_even_if_packet_dropped(self):
        self.output.sequence = 0xFFFFFFFE
        self.udp.sendto.side_effect = [1052, BlockingIOError(), 1052]
        self.output.send(bytes(3 * 1024))
        counters = [call.args[0][24:28] for call in self.udp.sendto.call_args_list]
        self.assertEqual(counters, [b"\xfe\xff\xff\xff", b"\xff" * 4, bytes(4)])
        self.assertEqual(self.output.drops, 1)
        self.assertEqual(self.output.sequence, 1)

    def test_stream_name_boundaries(self):
        for invalid in ("", "x" * 17, "Küche"):
            with self.subTest(name=invalid), self.assertRaises(ValueError):
                vban.Output(invalid, 6982)
        name = "1234567890ABCDEF"
        radio = vban.Output(name, 6982)
        self.addCleanup(radio.close)
        radio.send(bytes(1024))
        packet, target = self.udp.sendto.call_args.args
        self.assertEqual(packet[8:24], name.encode("ascii"))
        self.assertEqual(target, (LOOPBACK, 6982))
