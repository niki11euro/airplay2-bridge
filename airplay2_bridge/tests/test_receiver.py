"""No access to LAN or real audio. Run with the extracted shairport.py on PYTHONPATH."""
import asyncio
import base64
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import receiver


def metadata(code, value="", kind="ssnc"):
    encoded = base64.b64encode(value.encode())
    return (b"<item><type>" + kind.encode().hex().encode() + b"</type><code>" +
            code.encode().hex().encode() + b'</code><data encoding="base64">' +
            encoded + b"</data></item>\n")


def service(kind):
    return metadata("svrg", f"service={kind}\nname=Test\nport=7494\ntxt=key=test==\n")


class ReceiverTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.events = []
        self.audio = bytearray()
        self.r = receiver.Receiver("Test", 7494, 100, self.audio.extend,
                                   lambda kind, value: self.events.append((kind, value)))
        self.addAsyncCleanup(self.r.stop)

    def test_fragmented_metadata(self):
        stream = (service("_airplay._tcp") + service("_raop._tcp") + metadata("abeg") +
                  metadata("styp", "Realtime") + metadata("pvol", "-24.0,0,0,0") +
                  metadata("pvol", "NaN") + metadata("pvol", "-144.0") +
                  metadata("minm", "Köln", "core") + metadata("aend"))
        for n in range(0, len(stream), 5):
            self.r._metadata(stream[n:n+5])
        self.assertEqual(self.events[0][1]["txt"], {"key": "test=="})
        self.assertEqual(self.events[2:], [
            ("start", None), ("stream_type", "Realtime"), ("volume", 20),
            ("volume", 0), ("title", "Köln"), ("stop", None)])

    async def test_cancel_pending_pause(self):
        self.r._metadata(metadata("abeg") + metadata("paus") + metadata("prsm"))
        self.assertIsNone(self.r._pause)
        self.r._metadata(metadata("pfls") + metadata("aend"))
        self.assertIsNone(self.r._pause)
        self.assertFalse(self.r.active)
        self.assertEqual(self.events, [("start", None), ("stop", None)])

    def test_malformed_payloads(self):
        self.r._metadata(b"x" * 140000)
        self.r._metadata(service("_invalid") + metadata("pvol", ""))
        self.assertFalse(self.events)
        self.r._metadata(metadata("pvol", "-12.0,0,0,0"))
        self.assertEqual(self.events, [("volume", 60)])

    def executable(self, source):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        bundle = Path(temp.name)
        env = patch.dict(os.environ, MA_AIRPLAY2_BUNDLE=str(bundle), SUPERVISOR_TOKEN="fixture")
        env.start()
        self.addCleanup(env.stop)
        (bundle / "bin").mkdir()
        binary = bundle / "bin" / "shairport-sync"
        binary.write_text(f"#!{sys.executable}\n" + source)
        binary.chmod(0o700)

    async def test_start_fail_and_cleanup(self):
        self.executable("import sys; sys.exit(9)")
        with self.assertRaises(RuntimeError):
            await asyncio.wait_for(self.r.start(), 3)
        self.assertFalse(self.r.healthy)
        self.assertIsNone(self.r._tmp)
        self.assertFalse(self.r._fds)

    async def test_stderr_startup_failure_drains_without_disclosing_output(self):
        self.executable('''
import sys
sys.stderr.buffer.write(b"private-sender-token" * 100000)
sys.stderr.buffer.write(b"audio_backend_latency_offset has been set to zero.")
sys.exit(9)
''')
        with self.assertLogs(receiver.LOG, level="DEBUG") as records:
            with self.assertRaisesRegex(RuntimeError, "exited during startup"):
                await asyncio.wait_for(self.r.start(), 3)
        self.assertTrue(self.r.latency_reset)
        self.assertFalse(self.r.latency_ignored)
        self.assertEqual(len(records.output), 1)
        self.assertNotIn("private-sender-token", records.output[0])
        self.assertTrue(self.r._watcher.done())
        self.assertIsNone(self.r._proc)
        self.assertIsNone(self.r._tmp)
        self.assertFalse(self.r._fds)

    async def test_stderr_warning_scope_stop_and_restart(self):
        payload = service("_airplay._tcp") + service("_raop._tcp") + metadata("abeg")
        self.executable(f'''
import os, sys, time
from pathlib import Path
work = Path(sys.argv[-1]).parent
remote = os.open(work / "remote", os.O_RDWR)
os.write(2, b"private-credential" * 50000)
(work / "meta").write_bytes({payload!r})
os.read(remote, 256)
for _ in range(2):
    os.write(2, b"private-credential audio_backend_latency_off")
    time.sleep(0.02)
    os.write(2, b"set out of range -- ignored.\\n")
os.read(remote, 256)
os.write(2, b"private-credential audio_backend_latency_offset has ")
time.sleep(0.02)
os.write(2, b"been set to zero.\\n" + b"audio_backend_latency_offset has been set to zero.\\n")
while True:
    os.write(2, b"private-credential" * 1000)
''')
        self.r.offset_ms, self.r.advance_ms, self.r.listen_reserve = -560, 16, 320
        with self.assertLogs(receiver.LOG, level="DEBUG") as records:
            async with asyncio.timeout(5):
                await self.r.start()
                self.assertFalse(self.r.latency_ignored or self.r.latency_reset)
                self.assertTrue(self.r.command("volume", 44))
                while not self.r.latency_ignored:
                    await asyncio.sleep(.005)
                self.assertFalse(self.r.latency_reset)
                self.assertTrue(self.r.command("volume", 45))
                while not self.r.latency_reset:
                    await asyncio.sleep(.005)
                self.assertTrue(self.r.healthy)
                self.r._metadata(metadata("aend") + metadata("abeg"))
                self.assertFalse(self.r.latency_ignored)
                self.assertTrue(self.r.latency_reset)
                await self.r.stop()
                self.assertTrue(self.r._watcher.done())
                self.assertIsNone(self.r._proc)
                self.assertFalse(self.r._fds)
                await self.r.start()
                self.assertFalse(self.r.latency_reset or self.r.latency_ignored)
                await self.r.stop()
                self.assertTrue(self.r._watcher.done())
        logs = "\n".join(records.output)
        self.assertNotIn("private-credential", logs)
        self.assertIn("offset -560 ms, requested -896 ms, reserve 320 ms, advance 16 ms", logs)
        self.assertEqual(logs.count("Classic latency offset ignored"), 1)
        self.assertEqual(logs.count("Realtime latency offset reset to zero"), 1)

    async def test_clock_refuses_port_conflict(self):
        clock = receiver.NQPTP()
        with patch.object(receiver.socket, "socket") as test_socket:
            test_socket.return_value.__enter__.return_value.bind.side_effect = OSError("busy")
            with self.assertRaisesRegex(RuntimeError, "319"):
                await clock.start()
        self.assertFalse(clock.healthy)

    async def test_real_fifo_lifecycle(self):
        payload = service("_airplay._tcp") + service("_raop._tcp") + metadata("abeg")
        self.executable(f'''
import os, sys, re, time
from pathlib import Path
assert "SUPERVISOR_TOKEN" not in os.environ
config = Path(sys.argv[-1])
text = config.read_text()
assert 'output_format = "S32_LE";' in text and "output_rate = 48000;" in text
assert 'ignore_volume_control = "yes";' in text
work = config.parent
remote = os.open(work / 'remote', os.O_RDWR)
with (work / 'meta').open('wb') as file:
    file.write({payload!r})
with (work / 'audio').open('wb', buffering=0) as audio:
    audio.write(b'abc')
    time.sleep(0.01)
    audio.write(b'defgh')
    assert os.read(remote, 256) == b'volume 44\\n'
    time.sleep(0.02)
''')
        for offset, advance, reserve in ((100, 0, 0), (-850, 0, 0), (-560, 16, 320), (-1884, 16, 0)):
            self.r.offset_ms = offset
            self.r.advance_ms = advance
            self.r.listen_reserve = reserve
            await asyncio.wait_for(self.r.start(), 3)
            self.assertTrue(self.r.healthy)
            folder = self.r._remote.parent
            expected = (offset - advance - reserve) / 1000
            self.assertIn(f'offset_in_seconds = {expected:.3f};', (folder / 'receiver.conf').read_text())
            self.assertTrue(self.r.command("volume", 44))
            self.assertEqual(await asyncio.wait_for(self.r.wait(), 3), 0)
            self.assertFalse(self.r.healthy)
            self.assertFalse(self.r.command("pause"))
            self.assertEqual(self.events[-2:], [("withdraw", None), ("stop", None)])
            self.assertFalse(folder.exists())
            self.assertEqual(bytes(self.audio), b'abcdefgh')
            self.audio.clear()
            await self.r.stop()
        self.assertEqual(sum(kind == "withdraw" for kind, _ in self.events), 4)


if __name__ == "__main__":
    unittest.main()
