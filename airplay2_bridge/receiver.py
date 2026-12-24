"""AirPlay 2 workers for the standalone bridge.

Uses the unmodified shairport helper and configuration template from Better
AirPlay Receiver 0.11.0 (Apache 2.0). See LICENSE and NOTICE in the image.
The event loop owns the child processes, FIFO readers and their callbacks.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import fcntl
import logging
import math
import os
from pathlib import Path
import re
import socket
from directnetwork import ANY
import tempfile
from typing import Any, Callable

import shairport
from blockaudio import BlockAudioReader
from buffer_guard import BufferGuard

LOG = logging.getLogger("bridge.receiver")
TEMPLATE = Path(__file__).with_name("shairport-sync.conf")
if not TEMPLATE.is_file():
    TEMPLATE = Path(shairport.__file__).parent / "bin" / TEMPLATE.name
SERVICES = {"_raop._tcp", "_airplay._tcp"}
MAX_META = 128 * 1024
RESET_WARNING = b"audio_backend_latency_offset has been set to zero"
IGNORED_WARNING = b"audio_backend_latency_offset out of range -- ignored."
WARNING_OVERLAP = max(len(RESET_WARNING), len(IGNORED_WARNING)) - 1
CODE = re.compile(rb"<code>([0-9a-fA-F]{8})</code>")
KIND = re.compile(rb"<type>([0-9a-fA-F]{8})</type>")
PAYLOAD = re.compile(rb'<data encoding="base64">([^<]+)</data>')


def _service(text: str, port: int) -> dict[str, Any] | None:
    fields, txt = {}, {}
    for line in text.splitlines():
        key, _, val = line.partition("=")
        if key == "txt":
            tag, _, value = val.partition("=")
            txt[tag] = value
        else:
            fields[key] = val
    if (fields.get("service") not in SERVICES or not fields.get("name")
            or fields.get("port") != str(port) or not txt):
        return None
    return dict(service_type=fields["service"], name=fields["name"], port=port, txt=txt)


class _Worker:
    def __init__(self) -> None:
        self._proc: asyncio.subprocess.Process | None = None
        self._watcher: asyncio.Task | None = None
        self._ready = asyncio.Event()
        self._fault = False

    @property
    def healthy(self) -> bool:
        return bool(self._proc and self._proc.returncode is None and not self._fault
                    and self._ready.is_set())

    async def _spawn(self, binary: str, *args: str, stderr: int = asyncio.subprocess.DEVNULL) -> None:
        folder = Path(os.environ.get("MA_AIRPLAY2_BUNDLE", "/opt/ma-airplay2"))
        self._fault = False
        # The audio workers need neither application credentials nor an inherited stdin.
        self._proc = await asyncio.create_subprocess_exec(
            str(folder / "bin" / binary), *args, env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"},
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
            stderr=stderr,
        )
        self._watcher = asyncio.create_task(self._watch(self._proc))

    async def _watch(self, proc: asyncio.subprocess.Process) -> int:
        status = await proc.wait()
        if self._proc is proc:
            self._ready.set()  # wake a start in progress, which checks .healthy
            self._cleanup()
        return status

    async def wait(self) -> int:
        """Wait for exit without killing the shared child monitor on cancellation."""
        if self._watcher is None:
            raise RuntimeError("Worker has not started")
        return await asyncio.shield(self._watcher)

    def _cleanup(self) -> None:
        pass

    async def stop(self) -> None:
        proc, watcher = self._proc, self._watcher
        self._proc = None
        self._ready.clear()
        if proc and proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), 4)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                await proc.wait()
        if watcher:
            await asyncio.shield(watcher)
        self._cleanup()


class NQPTP(_Worker):
    """Single timing service shared by every receiver in this container."""

    async def start(self) -> None:
        if self.healthy:
            return
        await self.stop()
        # A partial IPv6 bind can mask a conflict with another IPv4 PTP service.
        for port in (319, 320):
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                try:
                    sock.bind((ANY, port))
                except OSError as exc:
                    raise RuntimeError(f"NQPTP cannot use UDP port {port}") from exc
        try:
            await self._spawn("nqptp")
            try:
                status = await asyncio.wait_for(self.wait(), 1.5)
            except TimeoutError:
                self._ready.set()
                if self.healthy:
                    LOG.info("NQPTP ready")
                    return
            else:
                raise RuntimeError(f"NQPTP failed during startup (exit {status})")
            raise RuntimeError("NQPTP exited during startup")
        except BaseException:
            await self.stop()
            raise


class Receiver(_Worker):
    """One shairport-sync process. Both callbacks are synchronous and must not block."""

    def __init__(self, name: str, port: int, offset_ms: int,
                 on_pcm: Callable[[bytes], None], on_event: Callable[[str, Any], None],
                 volume: float = 25) -> None:
        super().__init__()
        self.name = name
        self.port = int(port)
        self.offset_ms = int(offset_ms)
        self.advance_ms = 0
        self.listen_reserve = 0
        self.latency_reset = False
        self.latency_ignored = False
        self.flush_callback = None
        self.volume = volume
        self.on_pcm = on_pcm
        self.on_block = None
        self._blocks = BlockAudioReader()
        self.on_event = on_event
        self._tmp: tempfile.TemporaryDirectory | None = None
        self._remote: Path | None = None
        self._fds: list[int] = []
        self._services: set[str] = set()
        self._meta = bytearray()
        self._tail = b""
        self._pause: asyncio.TimerHandle | None = None
        self.active = False
        self.paused = False
        self.playing = False
        self.guard = BufferGuard(name)

    @property
    def streaming(self):
        """A flush invalidates measurements immediately, before the pause timer."""
        return self.active and not self.paused and self._pause is None

    async def _watch(self, proc: asyncio.subprocess.Process) -> int:
        """Drain this child's stderr before waiting, even during stop and startup failure."""
        # Never forward child output. Bounded reads also handle arbitrarily long
        # diagnostics without newlines or markers split across pipe writes.
        tail = b""
        if proc.stderr is not None:
            with contextlib.suppress(OSError):
                while chunk := await proc.stderr.read(16384):
                    if self._proc is not proc:
                        continue
                    data = tail + chunk
                    if not self.latency_reset and RESET_WARNING in data:
                        # Realtime modifies the global config for the child's lifetime.
                        self.latency_reset = True
                        LOG.warning("Shairport TCP %d: Realtime latency offset reset to zero", self.port)
                    if not self.latency_ignored and IGNORED_WARNING in data:
                        self.latency_ignored = True
                        LOG.warning("Shairport TCP %d: Classic latency offset ignored", self.port)
                    tail = data[-WARNING_OVERLAP:]
        return await super()._watch(proc)

    def _reader(self, path: Path, audio: bool) -> None:
        # RDWR keeps a writer open even when shairport pauses and closes its end.
        fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
        self._fds.append(fd)
        if audio and hasattr(fcntl, "F_SETPIPE_SZ"):
            with contextlib.suppress(OSError):
                fcntl.fcntl(fd, fcntl.F_SETPIPE_SZ, 512 * 1024)
        asyncio.get_running_loop().add_reader(fd, self._drain, fd, audio)

    def _drain(self, fd: int, audio: bool) -> None:
        try:
            for _ in range(1 if audio else 8):  # yield between large VBAN bursts
                try:
                    if audio:
                        playing = self.streaming and self.playing
                        raw = self.guard.read(fd, playing, aligned=not self._tail,
                                              framed=self.on_block is not None)
                    else:
                        raw = os.read(fd, 65536)
                except BlockingIOError:
                    return
                if not raw:
                    raise EOFError
                if not audio:
                    self._metadata(raw)
                    continue
                if self.on_block is not None:
                    for record in self._blocks.feed(raw):
                        self.on_block(record)
                    continue
                raw = self._tail + raw
                end = len(raw) & ~7  # S32_LE stereo, eight bytes per frame
                self._tail = raw[end:]
                if end:
                    self.on_pcm(raw[:end])
        except Exception as exc:
            self._fault = True
            LOG.error("%s pipe failed: %s", self.name, type(exc).__name__)
            asyncio.get_running_loop().remove_reader(fd)
            if self._proc and self._proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    self._proc.kill()

    async def start(self) -> None:
        if self.healthy:
            return
        await self.stop()
        try:
            self._tmp = tempfile.TemporaryDirectory(prefix=f"ap2-{self.port}-")
            work = Path(self._tmp.name)
            meta, audio, remote = (work / name for name in ("meta", "audio", "remote"))
            for pipe in (meta, audio, remote):
                os.mkfifo(pipe, mode=0o600)
            self._remote = remote
            self._reader(meta, False)
            self._reader(audio, True)
            requested = self.offset_ms - self.advance_ms - self.listen_reserve
            latency = shairport.LatencySettings.from_values(offset_ms=requested)
            if latency.offset_ms != requested:
                raise ValueError("AirPlay latency offset outside supported range")
            template = TEMPLATE.read_text(encoding="utf-8").replace(
                'include_cover_art = "yes"', 'include_cover_art = "no"'
            )
            if self.on_block is not None:
                # Match only the two literal directives before injecting device names.
                if template.count('output_backend = "pipe";') != 1 or template.count("\npipe =") != 1:
                    raise RuntimeError("Unknown Shairport template")
                template = template.replace('output_backend = "pipe";',
                                            'output_backend = "blockaudio";').replace(
                    "\npipe =", "\nblockaudio =")
            config = shairport.render_shairport_config(
                template, name=self.name, port=self.port, metadata_pipe=str(meta),
                audio_pipe=str(audio), remote_pipe=str(remote), latency=latency,
                default_volume=shairport.airplay_volume_from_percent(self.volume),
                airplay2=True, diagnostics=False,
            )
            if self.on_block is not None:
                LOG.info("%s BlockAudio SSBA v1, stereo S32_LE 48 kHz", self.name)
            conf = work / "receiver.conf"
            conf.write_text(config, encoding="utf-8")
            self.latency_reset = self.latency_ignored = False
            await self._spawn("shairport-sync", "--configfile", str(conf),
                              stderr=asyncio.subprocess.PIPE)
            try:
                await asyncio.wait_for(self._ready.wait(), timeout=15)
            except TimeoutError as exc:
                raise RuntimeError(f"{self.name}: missing AirPlay service metadata") from exc
            if not self.healthy:
                raise RuntimeError(f"{self.name}: shairport-sync exited during startup")
            LOG.info("AirPlay 2 ready: %s, TCP %d, offset %+d ms, requested %+d ms, "
                     "reserve %d ms, advance %d ms", self.name, self.port,
                     self.offset_ms, requested, self.listen_reserve, self.advance_ms)
        except BaseException:
            await self.stop()
            raise

    def command(self, command: str, volume: float | None = None) -> bool:
        """Send a single command to the patched AirPlay 2 receiver without blocking."""
        if not self._remote or not self.healthy:
            return False
        line = shairport.remote_pipe_line(command, volume)
        try:
            fd = os.open(self._remote, os.O_WRONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
            try:
                return os.write(fd, line) == len(line)
            finally:
                os.close(fd)
        except OSError:
            return False

    def _cleanup(self) -> None:
        self._cancel_pause()
        self.guard.reset()
        for fd in self._fds:
            asyncio.get_running_loop().remove_reader(fd)
            os.close(fd)
        self._fds.clear()
        self._remote = None
        self._tail = b""
        self._blocks.reset()
        self._meta.clear()
        if self._tmp:
            self._tmp.cleanup()
            self._tmp = None
        if self._services:
            self._services.clear()
            self.on_event("withdraw", None)
        if self.active:
            self.active = self.paused = False
            self.on_event("stop", None)

    def _cancel_pause(self) -> None:
        if self._pause:
            self._pause.cancel()
            self._pause = None

    def _pause_after_flush(self) -> None:
        self._pause = None
        if self.active and not self.paused:
            self.paused = True
            self.on_event("pause", None)

    def _metadata(self, chunk: bytes) -> None:
        # Only parse known, small metadata fields. Never log client tokens or payloads.
        self._meta.extend(chunk)
        while (end := self._meta.find(b"</item>")) != -1:
            raw = bytes(self._meta[:end])
            del self._meta[:end + 7]
            begin = raw.rfind(b"<item>")
            if begin < 0:
                continue
            raw = raw[begin:]
            kind, code = KIND.search(raw), CODE.search(raw)
            if not kind or not code:
                continue
            payload = PAYLOAD.search(raw)
            try:
                data = base64.b64decode(payload[1]).decode("utf-8", "replace") if payload else ""
            except ValueError:
                continue
            self._item(bytes.fromhex(kind[1].decode()), bytes.fromhex(code[1].decode()), data)
        if len(self._meta) > MAX_META:
            del self._meta[:-8]

    def _item(self, kind: bytes, code: bytes, text: str) -> None:
        if kind == b"core":
            if field := {b"asar": "artist", b"asal": "album", b"minm": "title"}.get(code):
                self.on_event(field, text[:1024])
            return
        if kind != b"ssnc":
            return
        if code == b"svrg":
            if service := _service(text, self.port):
                self._services.add(service["service_type"])
                self.on_event("mdns", service)
                if self._services == SERVICES:
                    self._ready.set()
        elif code == b"styp" and text.strip() in {"Classic", "Realtime", "Buffered"}:
            self.on_event("stream_type", text.strip())
        elif code == b"pvol":
            try:
                db = float(text.partition(",")[0])
            except ValueError:
                return
            if math.isfinite(db):
                db = max(-30, min(0, db))  # includes the special mute value (-144 dB)
                self.on_event("volume", round((db + 30) * 100 / 30))
        elif code == b"abeg":
            self._cancel_pause()
            self.guard.reset()
            self.latency_ignored = False
            self.active, self.paused = True, False
            self.on_event("start", None)
        elif code == b"aend":
            self._cancel_pause()
            self.guard.reset()
            if self.active:
                self.active = self.paused = False
                self.on_event("stop", None)
        elif code in (b"pfls", b"paus") and self.active and not self._pause:
            self.guard.reset()
            if self.flush_callback:
                self.flush_callback()
            self._pause = asyncio.get_running_loop().call_later(2, self._pause_after_flush)
        elif code in (b"prsm", b"pres"):
            self.guard.reset()
            self._cancel_pause()
            if self.active and self.paused:
                self.paused = False
                self.on_event("resume", None)
