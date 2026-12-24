"""Pace Shairport PCM on a per-receiver sample clock before transport.

The FIFO contains no playback timestamps. Estimate its release clock from
sample counts and monotonic read times. This cannot measure latency downstream
of the bridge. Only the FIFO guard may cut stale audio during normal playback.
"""
import asyncio
from collections import deque
from statistics import median

RESERVE_MS = 16
FRAME = 8                            # 48 kHz interleaved S32LE stereo
RATE = 48000 * FRAME                 # bytes per second
QUANTUM = 384 * FRAME                # 8 ms, three complete VBAN packets
CAPACITY = 12 * QUANTUM              # 96 ms, under 37 KiB per speaker
GAP = .120
BUCKET = .250
SLEW = .001                          # at most 1 ms/s after acquisition


class Timeline:
    """Schedule synchronous, nonblocking writes from a single asyncio loop.

    The caller advances Shairport by reserve_ms. A zero reserve selects the
    unmodified direct path. Reset before switching source or closing output.
    """

    def __init__(self, send_callback, reserve_ms=RESERVE_MS):
        if not 0 <= reserve_ms <= RESERVE_MS:
            raise ValueError("Invalid timeline reserve")
        self._send = send_callback
        self._reserve = reserve_ms / 1000
        self._timer = None
        self._queue = bytearray()
        self._lows = deque(maxlen=7)
        self.reset()

    def reset(self):
        """Invalidate the callback and every unsent frame at a stream boundary."""
        self._resyncs = 0
        self._clear()

    def _clear(self):
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        self._queue.clear()
        self._lows.clear()
        self._origin = self._last = self._low = None
        self._count = 0
        self._error = 0.
        self._settled = False

    def stats(self):
        recent = self._last is not None and self._loop.time() - self._last < GAP
        return {
            # A small phase correction does not interrupt this sample clock.
            # Discontinuities are counted separately by resyncs.
            "clock_ready": self._settled and recent,
            "locked": self._settled and recent and abs(self._error) <= .002,
            "error_ms": round(self._error * 1000, 3) if recent else 0.,
            "buffered_ms": round(len(self._queue) * 1000 / RATE, 3),
            "resyncs": self._resyncs,
        }

    def _observe(self, now):
        # A burst can contain any number of samples. Never infer time from the
        # number of callbacks, nor use the tail of a burst as a clock sample.
        candidate = now - self._count / RATE
        if self._origin is None:
            self._origin = candidate
            self._since = now
            return
        if now - self._last < .001:
            return
        if not self._settled and self._origin - candidate > .024:
            # Shairport can supply its silent lead-in in one write. Once we
            # see regular arrivals, do not pace that whole lead-in a second time.
            self._origin = candidate
            self._since = now
            self._low = None
            self._lows.clear()
            return
        self._low = candidate if self._low is None else min(self._low, candidate)
        elapsed = now - self._since
        if elapsed < BUCKET:
            return
        # Earliest observations are least delayed by scheduling. The median
        # rejects an anomalously early read or an entire late bucket.
        self._lows.append(self._low)
        self._low = None
        self._since = now
        if len(self._lows) < 3:
            return
        estimate = median(self._lows)
        skew = estimate - self._origin
        if not self._settled or abs(skew) >= .020:
            # An established phase step needs several consistent buckets.
            # A single stalled read cannot cause this discontinuity.
            if self._settled:
                self._resyncs += 1
            self._origin = estimate
            self._settled = True
        elif abs(skew) > .0002:
            limit = SLEW * elapsed
            self._origin += max(-limit, min(limit, skew))
        self._error = estimate - self._origin

    def feed(self, data: bytes):
        """Take complete PCM frames. Do not retain an unbounded launch burst."""
        if not data:
            return
        if not self._reserve:
            self._send(data)
            return
        if len(data) % FRAME:
            raise ValueError("Expected complete stereo frames")
        self._loop = asyncio.get_running_loop()
        now = self._loop.time()
        if self._last is not None and now - self._last >= GAP:
            # If the loop itself slept, don't replay stale pre-pause samples.
            self._clear()
            self._resyncs += 1
        if len(self._queue) + len(data) > CAPACITY:
            # Preserve the original live path for an oversized burst. Drain in
            # order instead of accumulating latency or deleting audio twice.
            previous = bytes(self._queue)
            self._clear()
            self._resyncs += 1
            if previous:
                self._send(previous)
            if len(data) > CAPACITY:
                self._send(data)
                return
        self._observe(now)
        self._last = now
        self._queue.extend(data)
        self._count += len(data)
        self._pump()

    def _deadline(self):
        return self._origin + self._reserve + (self._count - len(self._queue)) / RATE

    def _wake(self):
        self._timer = None
        # A long event-loop stall may deliver this timer before the next
        # read or pause event. Do not send a stale segment in that ordering.
        if self._last is not None and self._loop.time() - self._last >= GAP:
            self._clear()
            self._resyncs += 1
            return
        self._pump()

    def _pump(self):
        if not self._queue:
            return
        due = self._deadline()
        if self._timer is not None:
            if self._timer.when() == due:
                return
            self._timer.cancel()
            self._timer = None
        late = self._loop.time() - due
        if late >= -.00001:
            # Absolute deadlines avoid accumulating timer jitter. Coalesce only
            # blocks that have already fallen due after an event loop stall.
            size = (1 + int(max(0., late) * RATE / QUANTUM)) * QUANTUM
            block = bytes(self._queue[:size])
            del self._queue[:size]
            self._send(block)
            if not self._queue:
                return
            due = self._deadline()
        self._timer = self._loop.call_at(due, self._wake)


class AuditionDelay:
    """Temporary S32LE stereo delay for an already advanced, 48 kHz stream.

    The receiver supplies audio reserve_ms early. A zero delta restores the
    original timing. Moving later reuses real history, moving earlier skips a
    segment. Never change the number of frames handed to the transport.
    """

    _MS = RATE // 1000
    _FADE = 4 * _MS // FRAME

    def __init__(self, reserve_ms: int, max_extra_ms: int = 500):
        from struct import Struct

        if any(type(v) is not int or v < 0 for v in (reserve_ms, max_extra_ms)):
            raise ValueError("Invalid audition delay bounds")
        self.reserve_ms = reserve_ms
        self.max_extra_ms = max_extra_ms
        self._stereo = Struct("<ii")
        self.reset()

    def reset(self):
        """Discard all previous audio and any unfinished transition on flush."""
        self._history = bytearray((self.reserve_ms + self.max_extra_ms) * self._MS)
        self._write = 0
        self._current = self._next = None
        self._progress = 0

    def _read(self, data, offset, size, delay):
        # All positions here are bytes relative to the start of this input
        # block. Negative positions address the circular history before it.
        start = offset - delay
        if start >= 0:
            return data[start:start + size]
        history = memoryview(self._history)
        pos = (self._write + start) % len(history)
        past = min(-start, size)
        first = min(past, len(history) - pos)
        return b"".join((history[pos:pos + first], history[:past - first],
                         memoryview(data)[:size - past]))

    def _remember(self, data):
        capacity = len(self._history)
        if len(data) >= capacity:
            self._history[:] = memoryview(data)[-capacity:]
            self._write = 0
            return
        first = min(len(data), capacity - self._write)
        self._history[self._write:self._write + first] = data[:first]
        self._history[:len(data) - first] = data[first:]
        self._write = (self._write + len(data)) % capacity

    def _blend(self, old, new):
        # Complementary smoothstep gains. Both channels share one weight.
        # Exact integer endpoints and a convex mix keep even full scale safe.
        out = bytearray(len(old))
        end = self._FADE - 1
        scale = end ** 3
        for pos in range(0, len(old), FRAME):
            i = self._progress
            weight = i * i * (3 * end - 2 * i)
            a, b = self._stereo.unpack_from(old, pos)
            c, d = self._stereo.unpack_from(new, pos)
            left = a + ((c - a) * weight + scale // 2) // scale
            right = b + ((d - b) * weight + scale // 2) // scale
            self._stereo.pack_into(out, pos, left, right)
            self._progress += 1
        return out

    def feed(self, data: bytes, delta_ms: int) -> bytes:
        """Consume whole stereo frames, returning the same byte count immediately."""
        if (type(delta_ms) is not int or delta_ms % 10 or
                not -self.reserve_ms <= delta_ms <= self.max_extra_ms):
            raise ValueError("Invalid audition delay step")
        if len(data) % FRAME:
            raise ValueError("Expected complete stereo frames")
        if not data or not self._history:
            return data
        delay = (self.reserve_ms + delta_ms) * self._MS
        if self._current is None:
            self._current = delay
        if self._next is None and self._current == delay:
            result = self._read(data, 0, len(data), delay)
        else:
            # Finish a fade already in flight, then follow the latest request.
            # Even a rapid burst of taps never creates a queue of transitions.
            parts = []
            offset = 0
            while offset < len(data) and (self._next is not None or self._current != delay):
                if self._next is None:
                    self._next = delay
                    self._progress = 0
                size = min(len(data) - offset, (self._FADE - self._progress) * FRAME)
                old = self._read(data, offset, size, self._current)
                new = self._read(data, offset, size, self._next)
                parts.append(self._blend(old, new))
                offset += size
                if self._progress == self._FADE:
                    self._current, self._next = self._next, None
            if offset < len(data):
                parts.append(self._read(data, offset, len(data) - offset, self._current))
            result = b"".join(parts)
        self._remember(data)
        return result
