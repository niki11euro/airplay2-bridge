"""Turn Sendspin 48 kHz stereo S16LE into timestamped DLNA audio."""

from array import array
from fractions import Fraction
import sys

import av


_RATE = 48_000
_TIME_BASE = Fraction(1, _RATE)
_FRAME_BYTES = 4
_L16_BLOCK = (_RATE // 100) * _FRAME_BYTES
_GAP_US = 2_000


def _swap16(pcm: bytes) -> bytes:
    words = array("h", pcm)
    words.byteswap()
    return words.tobytes()


def _mp3_encoder() -> av.AudioCodecContext:
    encoder = av.CodecContext.create("libmp3lame", "w")
    encoder.layout = "stereo"
    encoder.sample_rate = _RATE
    encoder.time_base = _TIME_BASE
    encoder.format = "s16p"
    encoder.bit_rate = 320_000
    encoder.options = {"reservoir": "0"}
    encoder.open()
    if "reservoir" in encoder.options:
        raise RuntimeError("MP3 encoder did not accept reservoir=0")
    return encoder


class Packetizer:
    """One continuous output stream. Each timestamp refers to its first sample."""

    def __init__(self, codec: str):
        if codec not in ("l16", "mp3"):
            raise ValueError("Expected l16 or mp3")
        self._codec = codec
        self._encoder = None
        self._anchor_us = None
        self._samples = 0
        self._finished = False

    def _time(self, sample: int) -> int:
        # Never accumulate rounded microseconds or convert the server clock to float.
        return self._anchor_us + sample * 1_000_000 // _RATE

    def _encode(self, frame: av.AudioFrame | None) -> list[tuple[int, bytes]]:
        result = []
        for packet in self._encoder.encode(frame):
            # Raw MP3 has no gapless container. Negative PTS accounts for the
            # encoder and decoder delay audible at the start of this stream.
            if packet.pts is None or packet.time_base != _TIME_BASE:
                raise RuntimeError("Invalid MP3 sample clock")
            result.append((self._time(packet.pts), bytes(packet)))
        return result

    def feed(self, timestamp_us: int, pcm: bytes) -> list[tuple[int, bytes]]:
        """Ignore small timing jitter. Start fresh on a gap or backward jump."""
        if self._finished:
            raise RuntimeError("Packetizer already finished")
        if len(pcm) % _FRAME_BYTES:
            raise ValueError("Expected complete stereo S16LE frames")
        if not pcm:
            return []
        if self._anchor_us is None or abs(timestamp_us - self._time(self._samples)) > _GAP_US:
            # Discard pending samples and codec history across discontinuities.
            if self._codec == "mp3":
                self._encoder = _mp3_encoder()
            self._anchor_us = timestamp_us
            self._samples = 0

        count = len(pcm) // _FRAME_BYTES
        if self._codec == "l16":
            data = _swap16(pcm)
            result = [
                (self._time(self._samples + i // _FRAME_BYTES), data[i:i + _L16_BLOCK])
                for i in range(0, len(data), _L16_BLOCK)
            ]
        else:
            # PyAV converts packed samples to planar and collects full MPEG frames.
            frame = av.AudioFrame(format="s16", layout="stereo", samples=count)
            frame.planes[0].update(pcm if sys.byteorder == "little" else _swap16(pcm))
            frame.sample_rate = _RATE
            frame.time_base = _TIME_BASE
            frame.pts = self._samples
            result = self._encode(frame)
        self._samples += count
        return result

    def finish(self) -> list[tuple[int, bytes]]:
        """Drain a finite offline clip. For a live abort discard this instance."""
        if self._finished:
            return []
        self._finished = True
        return self._encode(None) if self._encoder is not None else []


# At 48 kHz one millisecond is exactly 48 complete stereo frames.
TRIM_LIMIT_MS = 300
_FRAMES_MS = _RATE // 1000
_FADE = 4 * _FRAMES_MS
_BLOCK = 10 * _FRAMES_MS


class LiveTap:
    """One continuous PCM epoch. Read close to playout, before either codec.

    A read at output frame f with trim t takes source frame f + 48*t.
    The client already subtracts the starting delay from the server clock.
    Only the read position changes during a stream. The HTTP cadence and
    the encoder's presentation timestamps stay on their original timeline.
    """

    def __init__(self, anchor_us, trim_ms):
        self.anchor_us = anchor_us
        self.applied = trim_ms
        # A fresh stream can start earlier/later without losing its first sample.
        self.cursor = -trim_ms * _FRAMES_MS
        self.begin = self.end = 0
        self.pcm = bytearray()

    def time(self, frame):
        return self.anchor_us + frame * 1_000_000 // _RATE

    def append(self, ts, data):
        if abs(ts - self.time(self.end)) > _GAP_US:
            return False
        self.pcm.extend(data)
        self.end += len(data) // _FRAME_BYTES
        return True

    @property
    def source(self):
        return self.cursor + self.applied * _FRAMES_MS

    def needs_more(self, target):
        # A transition needs both taps and the entire short crossfade.
        return (target != self.applied and self.cursor + target * _FRAMES_MS >= self.begin
                and self.end < self.cursor + max(target, self.applied) * _FRAMES_MS + _FADE)

    def _slice(self, start, count):
        offset = (start - self.begin) * _FRAME_BYTES
        return self.pcm[offset:offset + count * _FRAME_BYTES]

    def render(self, target):
        """Return at most 10 ms. Defer a change until both taps hold real PCM."""
        old = self.source
        dest = self.cursor + target * _FRAMES_MS
        if not self.begin <= old < self.end:
            raise ValueError("Empty PCM tap")
        change = (target != self.applied and dest >= self.begin
                  and max(old, dest) + _FADE <= self.end)
        start = dest if change else old
        count = min(self.end - start, _BLOCK)
        data = self._slice(start, count)
        if change:
            _blend(self._slice(old, _FADE), data)
            self.applied = target
        stamp = self.time(self.cursor)
        self.cursor += count
        # Keep precisely the history that any legal subsequent tap could use.
        discard = self.cursor - TRIM_LIMIT_MS * _FRAMES_MS - self.begin
        if discard > 0:
            del self.pcm[:discard * _FRAME_BYTES]
            self.begin += discard
        return stamp, bytes(data)


def _blend(previous, result):
    """4 ms smoothstep in signed stereo S16LE with a shared gain per frame."""
    from struct import Struct
    stereo = Struct("<hh")
    top = _FADE - 1
    scale = top ** 3
    for i in range(_FADE):
        pos = i * _FRAME_BYTES
        a, b = stereo.unpack_from(previous, pos)
        c, d = stereo.unpack_from(result, pos)
        w = i * i * (3 * top - 2 * i)
        stereo.pack_into(result, pos, a + ((c - a) * w + scale // 2) // scale,
                         b + ((d - b) * w + scale // 2) // scale)
