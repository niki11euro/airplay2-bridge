"""Incremental reader for Shairport Sync 5.9's local blockaudio FIFO.

Wire format: https://github.com/mikebrady/shairport-sync/blob/5.9/ADVANCED%20TOPICS/BlockAudio.md
The header uses host byte order. PCM always uses the bridge's S32_LE format.
"""
from dataclasses import dataclass
import struct
import zlib

__all__ = ["BlockAudioReader", "Record"]

_MAGIC = b"SSBA"
_HEADER = struct.Struct("=4sHHIIIHHIIQ")
_FORMAT = (2 << 25) | ((48000 // 2) << 6) | 9
_TIMED, _FLUSH, _STOP = 1, 2, 4
# Local safety bound, not a wire-format limit. Allow a large untimed lead-in
# (over 10 seconds at 384 kB/s), but never buffer an arbitrary uint32 length.
_MAX_PAYLOAD = 4 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class Record:
    pcm: bytes
    play_ns: int | None
    rtp: int
    flush: bool
    stop: bool
    sequence: int
    discontinuity: bool


def _header(buf: bytearray, start: int):
    """Validate a complete candidate before trusting its length or format."""
    header = buf[start:start + _HEADER.size]
    _, version, length, size, seq, crc, flags, reserved, fmt, rtp, when = _HEADER.unpack(header)
    if version != 1 or length != _HEADER.size:
        return None
    header[16:20] = b"\0" * 4
    if zlib.crc32(header) != crc or reserved:
        return None
    if size:
        if flags not in (0, _TIMED):
            return None
        if fmt != _FORMAT:
            raise ValueError(f"Expected 48000 Hz stereo S32_LE, received SSBA format 0x{fmt:08x}")
        if size % 8 or size > _MAX_PAYLOAD:
            return None
    elif flags not in (_FLUSH, _STOP, _FLUSH | _STOP):
        return None
    return size, seq, flags, rtp, when


class BlockAudioReader:
    """Feed arbitrary FIFO reads, including partial and coalesced records.

    On discontinuity discard any queued audio *before* handling that record.
    Explicit flush/stop are returned as empty records, even with no preceding
    audio. Call reset() on EOF or worker replacement and clear downstream
    queues there as well. A format mismatch raises and resets the parser.
    """

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self._buf = bytearray()
        self._pending = None
        self._expected = None
        self._lost = False
        self._scan = 0

    def _find_header(self, limit: int):
        # A cancelled writer can leave a short payload. A reader holding its
        # own write descriptor sees the next header *inside* the old payload
        # instead of EOF. Scan only new bytes, retaining split candidates.
        buf = self._buf
        while self._scan < limit:
            i = buf.find(_MAGIC, self._scan, limit + len(_MAGIC) - 1)
            if i < 0:
                # Avoid waiting for the next header after every complete block.
                # Only a possible prefix at the very end requires more bytes.
                keep = next((n for n in (3, 2, 1)
                             if buf.endswith(_MAGIC[:n], self._scan)), 0)
                self._scan = min(limit, len(buf) - keep)
                break
            self._scan = i
            if len(buf) - i < _HEADER.size:
                break
            candidate = _header(buf, i)
            if candidate is not None:
                return candidate
            self._scan += 1
        return None

    def feed(self, data: bytes) -> list[Record]:
        """Return complete records. play_ns is Shairport's local clock, not Unix time."""
        buf = self._buf
        buf.extend(data)
        records = []
        while True:
            limit = self._pending[0] if self._pending is not None else len(buf)
            try:
                candidate = self._find_header(limit)
            except ValueError:
                self.reset()
                raise
            if candidate is not None:
                if self._pending is not None or self._scan:
                    self._lost = True
                del buf[:self._scan + _HEADER.size]
                self._pending = candidate
                self._scan = 0
                continue
            if self._pending is None:
                if self._scan:
                    self._lost = True
                    del buf[:self._scan]
                    self._scan = 0
                break
            if self._scan < limit:
                break
            size, seq, flags, rtp, when = self._pending
            gap = self._expected is not None and seq != self._expected
            records.append(Record(
                pcm=bytes(buf[:size]), play_ns=when if flags & _TIMED else None,
                rtp=rtp, flush=bool(flags & _FLUSH), stop=bool(flags & _STOP),
                sequence=seq, discontinuity=self._lost or gap,
            ))
            del buf[:size]
            self._expected = (seq + 1) & 0xFFFFFFFF
            self._lost = False
            self._pending = None
            self._scan = 0
        return records
