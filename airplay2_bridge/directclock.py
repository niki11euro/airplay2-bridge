"""Turn a single Shairport BlockAudio stream into timed Sendspin PCM.

The caller supplies paired readings of the local Shairport clock (usually
CLOCK_MONOTONIC_RAW) and the shared Sendspin server clock for every record.
No clock epoch, queue or timing state is shared between receivers.
"""
from array import array
import sys

RATE = 48_000
CHUNK_US = 25_000
FRAMES = 1200
MIN_LEAD_US = 50_000
MAX_LEAD_US = 5_000_000
MAX_PHASE_STEP = 48  # at most 4% temporary speed change, never jump a tap
MAX_UNTIMED = RATE // 10


def _s16(pcm):
    """Keep the signed high word of each little-endian 32-bit sample."""
    data = bytearray(len(pcm) // 2)
    data[::2] = pcm[2::4]
    data[1::2] = pcm[3::4]
    return data


def _stretch(data, count):
    """Map a forward-only run of stereo frames to exactly 25 ms.

    Both channels use the same fractional index. Preserve both endpoints so
    successive chunks neither replay history nor skip the join.
    """
    if count == FRAMES:
        return bytes(data)
    src = array("h", data)
    if sys.byteorder != "little":
        src.byteswap()
    out = array("h", [0]) * (FRAMES * 2)
    den = FRAMES - 1
    for i in range(den):
        j, weight = divmod(i * (count - 1), den)
        j *= 2
        left, right = src[j], src[j + 1]
        out[2*i] = left + ((src[j+2] - left) * weight + den//2) // den
        out[2*i+1] = right + ((src[j+3] - right) * weight + den//2) // den
    out[-2:] = src[-2:]
    if sys.byteorder != "little":
        out.byteswap()
    return out.tobytes()


class DirectClock:
    """Independent 48 kHz stereo S32_LE input and S16_LE output timeline.

    Positive offset_ms and live_ms mean later. offset_ms may change while
    running. requested_ms is the offset actually applied by Shairport.
    The owner must also clear already committed downstream audio on a flush,
    stop or discontinuity. A change to stats()['resyncs'] signals a boundary.
    """

    def __init__(self, requested_ms, offset_ms):
        self.requested_ms = requested_ms
        self.offset_ms = offset_ms
        self.reset()

    def reset(self):
        self.timed = self.untimed = self.discards = self.breaks = 0
        self.chunks = self.adjusted = self.late = self.holes = 0
        self._clear()

    def _clear(self):
        self._pending = bytearray()
        self._next_us = self._expected = self._previous = None
        self._lead = self._applied = None
        self._untimed = self._stable = self._error = 0

    def _boundary(self):
        self.breaks += 1
        self._clear()

    def stats(self):
        ready = self._stable >= 10 and self._untimed == 0
        return dict(timed_blocks=self.timed, untimed_blocks=self.untimed,
                    block_discards=self.discards, block_gaps=self.holes,
                    late_blocks=self.late, resyncs=self.breaks, chunks=self.chunks,
                    frame_adjustment=self.adjusted, clock_ready=ready,
                    locked=ready and abs(self._error) <= 96,
                    error_ms=round(self._error / 48, 3),
                    buffered_ms=round(len(self._pending) / 192, 3),
                    lead_ms=None if self._lead is None else round(self._lead / 1000, 3),
                    applied_ms=self._applied)

    def feed(self, record, raw_ns, server_us, live_ms=0):
        """Return (play_start_us, pcm) pairs, never an incomplete or stale chunk."""
        if record.discontinuity or record.flush or record.stop:
            self.holes += int(record.discontinuity)
            self._boundary()
        if not record.pcm:
            return []
        if len(record.pcm) % 8:
            raise ValueError("Incomplete stereo S32_LE frame")
        n = len(record.pcm) // 8
        trim = self.offset_ms + live_ms
        # Integer milliframes: one microsecond is 48 units and one frame is
        # 1000 units. Never accumulate rounded microsecond block durations.
        if record.play_ns is None:
            self.untimed += 1
            if self._expected is None:
                return []
            self._untimed += n
            self._stable = 0
            if self._untimed > MAX_UNTIMED:
                self._boundary()
                return []
            stamp = self._expected
        else:
            self.timed += 1
            # Subtract RAW readings before conversion, never mix clock epochs.
            source_us = server_us + (record.play_ns - raw_ns + 500) // 1000
            stamp = (source_us - self.requested_ms * 1000) * 48
            self._untimed = 0
            if self._expected is not None and (
                    stamp <= self._previous or abs(stamp - self._expected) > 4000 * 48):
                self._boundary()
        target = stamp + trim * 48_000
        if self._next_us is not None and self._next_us < server_us + MIN_LEAD_US:
            # A stalled reader must not drain old audio into the next epoch.
            self._boundary()
            self.discards += 1
            self.late += 1
            if record.play_ns is None:
                return []
        if self._next_us is None:
            start = (target + 24) // 48
            lead = start - server_us
            if lead < MIN_LEAD_US or lead > MAX_LEAD_US:
                self.discards += 1
                self.late += int(lead < MIN_LEAD_US)
                return []
            self._next_us = start
        self._previous = stamp
        self._expected = stamp + n * 1000
        # Time error at the current input position, including any fractional
        # output chunk carried from previous calls. Re-evaluate on every PTP
        # timestamp, so source drift and trim changes have the same sign.
        diff = target - self._next_us * 48 - len(self._pending) // 4 * 1000
        self._error = (diff + 500) // 1000
        self._pending.extend(_s16(record.pcm))
        result = []
        while True:
            step = max(-MAX_PHASE_STEP, min(MAX_PHASE_STEP, self._error))
            if abs(step) <= 2:  # tolerate about 42 microseconds of timestamp jitter
                step = 0
            need = FRAMES - step
            if len(self._pending) < need * 4:
                break
            chunk = _stretch(self._pending[:need*4], need)
            del self._pending[:need*4]
            result.append((self._next_us, chunk))
            self._lead = self._next_us - server_us
            self._next_us += CHUNK_US
            self.chunks += 1
            self.adjusted += step
            self._error -= step
            self._stable = self._stable + 1 if not self._untimed and abs(self._error) <= 96 else 0
        self._applied = round(trim - self._error / 48, 3)
        return result
