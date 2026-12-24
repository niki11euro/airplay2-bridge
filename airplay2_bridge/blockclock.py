"""Schedule decoded Shairport 5.9 blocks on their local presentation clock.

The MA sources still accept PCM, not timestamped frames. The deadline here
is the *handoff* to the existing audition buffer, never a DAC observation.
"""
import asyncio
from collections import deque
import logging
import struct
import time

from timeline import FRAME, RATE

LOG = logging.getLogger("bridge.blockaudio")
NS = 1_000_000_000
# Shairport releases pipe and blockaudio about this far ahead of playback.
# Its play_time already includes requested_ms = offset - advance - audition.
LEAD_NS = NS
CLOCK = getattr(time, "CLOCK_MONOTONIC_RAW", time.CLOCK_MONOTONIC)
MAX_EARLY = .250
MAX_LATE = .120
HOLD = .096
SAMPLE = struct.Struct("<ii")


def raw_ns():
    return time.clock_gettime_ns(CLOCK)


def adjust(data, frames):
    """Add or remove one stereo frame with a short, phase-coherent crossfade."""
    if frames not in (-1, 1) or len(data) < 64 * FRAME:
        raise ValueError("Invalid clock correction")
    first = len(data) // FRAME // 2 - 24
    pos = first * FRAME
    end = pos + 48 * FRAME
    blend = bytearray(48 * FRAME)
    for i in range(48):
        a, b = SAMPLE.unpack_from(data, pos + i * FRAME)
        c, d = SAMPLE.unpack_from(data, pos + (i - frames) * FRAME)
        SAMPLE.pack_into(blend, i * FRAME, a + (c - a) * i // 47, b + (d - b) * i // 47)
    return data[:pos] + blend + data[end - frames * FRAME:]


class BlockClock:
    def __init__(self, send, advance_ms, guard, invalidate):
        self._send, self._guard, self._invalidate = send, guard, invalidate
        self._lead = LEAD_NS - advance_ms * 1_000_000
        self._queue = deque()
        self._timer = None
        self.reset()

    def reset(self):
        self.timed = self.untimed = self.discards = self.breaks = 0
        self.corrected = self.late = self.holes = 0
        self.max_late_ms = 0.
        self._clear()

    def _clear(self):
        if self._timer:
            self._timer.cancel()
            self._timer = None
        self._queue.clear()
        self._bytes = 0
        self._next = self._last = self._since = self._previous = None
        self._untimed_len = self._error = 0.
        self._stable = 0
        self._anchored = False

    def boundary(self, lost=False):
        self._clear()
        if lost:
            self.breaks += 1
            self.holes += 1

    def _discontinuity(self):
        self._clear()
        self.breaks += 1
        self._invalidate()

    def stats(self):
        recent = self._last is not None and 0 <= self._loop.time() - self._last < .120
        ready = bool(recent and self._anchored and self._stable >= 16
                     and self._last - self._since >= .25)
        return dict(clock_ready=ready, locked=ready and abs(self._error) <= .002,
                    error_ms=round(self._error * 1000, 3) if recent else 0.,
                    buffered_ms=round(self._bytes * 1000 / RATE, 3), resyncs=self.breaks,
                    timed_blocks=self.timed, untimed_blocks=self.untimed,
                    block_discards=self.discards, block_gaps=self.holes,
                    late_blocks=self.late, max_late_ms=round(self.max_late_ms, 2),
                    frame_adjustment=self.corrected)

    def _drop(self, size):
        self.discards += 1
        self._stable = 0
        self._anchored = False
        self._guard.trims += 1
        self._guard.trimmed += size

    def feed(self, record):
        data = record.pcm
        if not data:
            return
        loop = self._loop = asyncio.get_running_loop()
        # Convert the difference on this kernel, not an absolute RAW time
        # into asyncio's distinct MONOTONIC epoch. Re-sample on each record.
        stamp = raw_ns()
        now = loop.time()
        if record.play_ns is None:
            if self._anchored:
                self.breaks += 1  # visible to a measurement even after reacquisition
            self.untimed += 1
            self._stable = 0
            self._anchored = False
            if self._next is None:
                return  # initial unanchored prefill, sometimes seconds in one write
            self._untimed_len += len(data) / RATE
            if self._untimed_len > HOLD:
                self._discontinuity()
                return
            due = self._next
        else:
            self.timed += 1
            due = now + (record.play_ns - stamp - self._lead) / NS
            if not self._anchored:
                self._since = now
            self._untimed_len = 0.
            if due - now > MAX_EARLY or now - due > 1.:
                if self._next is not None:
                    self._discontinuity()
                self._drop(len(data))
                return
            if now - due > MAX_LATE and self._guard.enabled:
                # Trim only complete, decoded, expired records. Never splice an SSBA pipe.
                if self._next is not None:
                    self._discontinuity()
                self._drop(len(data))
                return
            if (self._previous is not None and
                    (due <= self._previous or abs(due - self._next) > .048)):
                self._discontinuity()
                self._since = now
            self._error = 0. if self._next is None else due - self._next
            if abs(self._error) > .002:
                # A phase step is not slow oscillator drift. Re-anchor the
                # sample counter once, without modifying a burst of frames.
                self.breaks += 1
                self._next = due
                self._stable = 0
                self._since = now
            else:
                self._stable += 1
                if abs(self._error) > .00025 and len(data) >= 64 * FRAME:
                    step = 1 if self._error > 0 else -1
                    data = adjust(data, step)
                    self.corrected += step
            if self.timed == 1:
                LOG.info("%s BlockAudio first timed block, handoff in %.2f ms",
                         self._guard.name, (due - now) * 1000)
            self._anchored = True
        if self._bytes + len(data) > RATE // 2 or len(self._queue) >= 256:
            self._discontinuity()
            self._drop(len(data))
            return
        self._next = (due if self._next is None else self._next) + len(data) / RATE
        self._previous, self._last = due, now
        self._queue.append((due, data))
        self._bytes += len(data)
        if self._timer is None:
            self._pump()

    def _pump(self):
        self._timer = None
        while self._queue:
            due, data = self._queue[0]
            lag = self._loop.time() - due
            if lag < -.000001:
                self._timer = self._loop.call_at(due, self._pump)
                return
            self._queue.popleft()
            self._bytes -= len(data)
            self.max_late_ms = max(self.max_late_ms, lag * 1000)
            if lag > .005:
                self.late += 1
            if lag > MAX_LATE and (self._guard.enabled or lag > 1.):
                self._drop(len(data))
                continue
            self._send(data)
