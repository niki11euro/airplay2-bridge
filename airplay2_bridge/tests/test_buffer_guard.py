"""Finite local streams only. Never connect to a player or start music."""
import os
import socket
import struct
import unittest
from unittest.mock import patch

import buffer_guard as bg
from buffer_guard import BufferGuard, CHUNK, MS, RESERVE, pending_bytes
from vban import Output


class GuardTests(unittest.TestCase):
    def setUp(self):
        self.guard = BufferGuard("test")
        self.clock = self.enterContext(patch.object(bg, "time"))
        self.clock.monotonic.return_value = 0.
        # A local socketpair permits a controlled unread level even on 16K BSD pipes.
        self.rx, self.tx = socket.socketpair()
        for sock in (self.rx, self.tx):
            self.addCleanup(sock.close)
            sock.setblocking(False)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 180000)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 180000)
        self.fd = self.rx.fileno()

    def sample(self, now, queued_ms, *, playing=True, aligned=True):
        self.clock.monotonic.return_value = now
        needed = queued_ms * MS - pending_bytes(self.fd)
        if needed > 0:
            self.tx.sendall(b'x' * needed)
        elif needed < 0:
            self.assertEqual(len(self.rx.recv(-needed)), -needed)
        return self.guard.read(self.fd, playing, aligned)

    def simulate(self, end, ms=115):
        for i in range(end):
            self.sample(i * .032, ms)

    def test_fifo_reads_frames_verbatim(self):
        rd, wr = os.pipe()
        try:
            os.write(wr, b'12345678' * 12)
            self.assertEqual(pending_bytes(rd), 96)
            self.assertEqual(self.guard.read(rd, True), b'12345678' * 12)
            self.assertEqual(pending_bytes(rd), 0)
        finally:
            os.close(wr)
            os.close(rd)

    def test_sustained_backlog_uses_lowest_after_read_and_keeps_reserve(self):
        # 115 ms on arrival, 83 ms left after ordinary reads. At 10.24 s
        # the first sample counts. Six further samples span 3.072 s.
        self.simulate(416)
        self.assertEqual(self.guard.trims, 0)
        self.assertEqual(self.guard.high_count, 6)
        with self.assertLogs("bridge.buffer", level="INFO") as logs:
            result = self.sample(416 * .032, 115)
        self.assertEqual(len(result), RESERVE)
        self.assertIn("63.0 ms", logs.output[0])
        self.assertEqual(self.guard.trimmed, 63 * MS)
        self.assertEqual(pending_bytes(self.fd), 32 * MS)
        self.assertEqual(self.guard.high_count, 0)
        for i in range(417, 500):
            self.sample(i * .032, 115)
        self.assertEqual(self.guard.trims, 1)
        self.guard.begin()
        self.assertEqual((self.guard.samples, self.guard.trims), (0, 0))

    def test_exact_64ms_bursts_clear_between_samples(self):
        for i in range(250):
            first = self.sample(i * .064, 64)
            second = self.guard.read(self.fd, True)
            self.assertEqual(first + second, bytes([120]) * 64 * MS)
            self.assertEqual(pending_bytes(self.fd), 0)
        self.assertEqual(self.guard.trims, 0)

    def test_full_chunks_can_drain_to_zero(self):
        for i in range(250):
            a = self.sample(i * .064, 96)
            b = self.guard.read(self.fd, True)
            c = self.guard.read(self.fd, True)
            self.assertEqual(len(a + b + c), 96 * MS)
        self.assertEqual(self.guard.trims, 0)

    def test_at_threshold_and_short_transient_do_nothing(self):
        self.simulate(440, 92)  # 60 ms after the read
        self.assertEqual(self.guard.high_count, 0)
        for i in range(440, 530):
            self.sample(i * .032, 115)
        self.sample(530 * .032, 8)
        self.assertEqual((self.guard.trims, self.guard.high_count), (0, 0))

    def test_intermediate_low_point_also_counts(self):
        self.simulate(416)
        self.sample(415.5 * .032, 93)
        self.sample(416 * .032, 115)
        self.assertEqual(self.guard.trimmed, 41 * MS)

    def test_gap_cancels_pending_trim(self):
        self.simulate(416)
        self.sample(14., 115)
        self.assertEqual((self.guard.gaps, self.guard.trims, self.guard.high_count), (1, 0, 0))
        self.assertEqual(self.guard.started, 14.)

    def test_pause_or_unaligned_read_resets(self):
        for flag in ("playing", "aligned"):
            self.guard.begin()
            self.simulate(416)
            self.sample(416 * .032, 115, **{flag: False})
            self.assertIsNone(self.guard.started)
            self.assertEqual((self.guard.high_count, self.guard.trims), (0, 0))

    def test_error_or_empty_fifo_cannot_trigger_trim(self):
        self.simulate(416)
        with patch.object(bg, 'pending_bytes', side_effect=OSError), self.assertLogs("bridge.buffer"):
            self.clock.monotonic.return_value = 416 * .032
            self.assertEqual(len(self.guard.read(self.fd, True)), CHUNK)
        self.assertEqual((self.guard.trims, self.guard.failures, self.guard.high_count), (0, 1, 0))
        self.rx.recv(200000)
        with self.assertRaises(BlockingIOError):
            self.guard.read(self.fd, True)
        self.assertEqual(self.guard.high_count, 0)

    def test_trim_cap_and_disable(self):
        self.simulate(417, 178)
        self.assertEqual(self.guard.trimmed, 80 * MS)
        self.guard.begin()
        self.guard.enabled = False
        self.simulate(500)
        self.assertGreater(self.guard.samples, 20)
        self.assertEqual(self.guard.trims, 0)

    def test_splice_respects_channels_and_extremes(self):
        old = struct.pack("<ii", -2147483648, 2147483647)
        new = struct.pack("<ii", 2147483647, -2147483648)
        data = bg.splice(old * 2400 + new * 960, 50 * MS)
        self.assertEqual(len(data), RESERVE)
        self.assertEqual(data[:8], old)
        self.assertEqual(data[95*8:], new * (960 - 95))
        for a,b in struct.iter_unpack("<ii", data):
            self.assertIn(a+b, (-1,-2))

    def test_send_errors_gaps_and_resume_are_separate(self):
        with patch("vban.socket.socket") as make, patch("vban.time") as clock:
            out = Output("test", 7000)
            sock = make.return_value
            clock.monotonic.return_value = 0.
            out.send(bytes(1024 + 8))
            clock.monotonic.return_value = .12
            out.send(bytes(1024))
            sock.sendto.side_effect = BlockingIOError
            out.send(bytes(1024))
            self.assertEqual((out.sent, out.drops, out.gaps), (2,1,1))
            self.assertEqual(len(out.buffer), 8)
            out.boundary()
            self.assertEqual(out.buffer, b"")
            self.assertIn("UDP errors 1", out.summary())
            out.begin()
            self.assertEqual((out.sent, out.drops, out.gaps, out.sequence), (0,0,0,3))
            out.close()
