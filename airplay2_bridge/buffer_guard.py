"""Measure the Shairport FIFO at the single reader, just before VBAN output.

Thresholds follow Better AirPlay Receiver 0.11.0. No second clock paces
the stream. An empty pipe between samples rules out a sustained backlog.
"""
import fcntl
import logging
import os
import struct
import termios
import time

LOG = logging.getLogger("bridge.buffer")
FRAME = 8                         # 48 kHz, stereo S32LE
MS = 48 * FRAME
CHUNK = 32 * MS                   # at most 12 VBAN packets per ordinary read
INTERVAL = 0.5
GRACE = 10.0
WINDOW = 3.0
THRESHOLD = 60 * MS
RESERVE = 20 * MS
TRIM_LIMIT = 80 * MS
GAP = 0.100


def pending_bytes(fd):
    return struct.unpack("i", fcntl.ioctl(fd, termios.FIONREAD, bytes(4)))[0]


def splice(raw, skip):
    """Short stereo crossfade at the cut. Caller guarantees at least 20 ms left."""
    fade = 96                     # 2 ms
    sample = struct.Struct("<ii")
    result = bytearray(raw[skip:])
    for frame in range(fade):
        pos = frame * FRAME
        a, b = sample.unpack_from(raw, pos)
        c, d = sample.unpack_from(result, pos)
        weight = fade - 1 - frame
        sample.pack_into(result, pos, (weight*a + frame*c) // (fade-1),
                         (weight*b + frame*d) // (fade-1))
    return bytes(result)


class BufferGuard:
    def __init__(self, name):
        self.name = name
        self.enabled = True
        self.diagnostics = False
        self.begin()

    def begin(self):
        self.max_pending = self.samples = self.failures = 0
        self.trims = self.trimmed = self.gaps = 0
        self.max_gap = 0.
        self.last_report = None
        self.reset()

    def clear_window(self):
        self.first = self.minimum = self.last_high = None
        self.high_count = 0

    def reset(self):
        self.last_audio = self.started = self.next_sample = None
        self.clear_window()

    def _excess(self, now, filled):
        if not self.enabled or now - self.started < GRACE or filled <= THRESHOLD:
            self.clear_window()
            return 0
        if self.last_high is None or now - self.last_high > INTERVAL * 1.5:
            self.clear_window()
            self.first = now
            self.minimum = filled
        self.minimum = min(self.minimum, filled)
        self.last_high = now
        self.high_count += 1
        if now - self.first < WINDOW or self.high_count < 7:
            return 0
        excess = min(TRIM_LIMIT, self.minimum - RESERVE)
        self.clear_window()
        return excess - excess % FRAME

    def _level(self, fd):
        try:
            return pending_bytes(fd)
        except (OSError, ValueError, AttributeError, struct.error):
            if not self.failures:
                LOG.warning("%s FIFO measurement unavailable, passing audio through", self.name)
            self.failures += 1
            return 0

    def _measure(self, fd, now):
        self.next_sample = now + INTERVAL
        filled = self._level(fd)
        self.samples += 1
        self.max_pending = max(self.max_pending, filled)
        if self.diagnostics and now - self.last_report >= 30:
            self.last_report = now
            LOG.info("%s FIFO now %.1f ms, %s", self.name, filled/MS, self.summary())
        return self._excess(now, filled)

    def read(self, fd, playing, aligned=True, *, framed=False):
        """Nonblocking read. Never queue a pending cut or use a second FIFO reader."""
        skip = 0
        now = time.monotonic()
        if not playing or not aligned:
            self.reset()
        else:
            if self.last_audio is not None and now - self.last_audio >= GAP:
                self.gaps += 1
                self.max_gap = max(self.max_gap, now - self.last_audio)
                self.reset()
            if self.started is None:
                self.started = self.next_sample = now
                if self.last_report is None:
                    self.last_report = now
            if now >= self.next_sample:
                skip = self._measure(fd, now)
                # Headers and PCM can both cross read boundaries. Only the
                # deadline scheduler may discard decoded BlockAudio frames.
                if framed:
                    skip = 0
        size = skip + RESERVE if skip else CHUNK
        try:
            raw = os.read(fd, size)
        except BlockingIOError:
            self.clear_window()
            raise
        if len(raw) < size:
            # Even one short read invalidates earlier high-water samples.
            self.clear_window()
            skip = 0
        elif self.high_count:
            # Exact multiples of CHUNK can drain without a short read or EAGAIN.
            # Verify the low point after every read in a candidate window.
            remaining = self._level(fd)
            if remaining <= THRESHOLD:
                self.clear_window()
            else:
                self.minimum = min(self.minimum, remaining)
        if raw and playing and aligned:
            self.last_audio = now
        if not skip:
            return raw
        self.trims += 1
        self.trimmed += skip
        LOG.info("%s FIFO corrected %.1f ms, at least %d ms retained",
                 self.name, skip/MS, RESERVE//MS)
        return splice(raw, skip)

    def summary(self):
        return (f"FIFO samples {self.samples}, peak {self.max_pending/MS:.1f} ms, "
                f"measurement errors {self.failures}, trims {self.trims} "
                f"({self.trimmed/MS:.1f} ms), input gaps >=100 ms {self.gaps} "
                f"(max {1000*self.max_gap:.1f} ms)")
