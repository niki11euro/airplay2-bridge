"""Compile the unmodified Shairport Sync 5.9 FIFO writer, with daemon services stubbed."""
import os
from pathlib import Path
import selectors
import subprocess
import sys
import tempfile
import shutil
import tarfile
import unittest

from blockaudio import BlockAudioReader, Record

HERE = Path(__file__).resolve().parent
ARCHIVE = Path(os.environ.get("SHAIRPORT_SOURCE", HERE.parent / "inputs" / "shairport-sync-5.9.tar.gz"))


@unittest.skipUnless(ARCHIVE.is_file(), "Set SHAIRPORT_SOURCE to the verified Shairport Sync 5.9 source archive")
@unittest.skipUnless(shutil.which("cc"), "C compiler unavailable")
class CIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory(dir=HERE)
        cls.addClassCleanup(temp.cleanup)
        cls.build = Path(temp.name)
        with tarfile.open(ARCHIVE) as ar:
            ar.extractall(cls.build, filter="data")
        # Both release and commit archives use a single shairport-sync-* root.
        SPS, = (p for p in cls.build.glob("shairport-sync-*") if p.is_dir())
        cls.writer = cls.build / "ssba_writer"
        # Preserve the actual common.h enums and encoding macros, audio.h ABI,
        # and the implementation of the byte-width lookup from common.c.
        (cls.build / "libconfig.h").write_text(
            "typedef struct config_t config_t; typedef struct config_setting_t config_setting_t;\n")
        common = (SPS / "common.c").read_text()
        start = common.index("unsigned int sps_format_sample_size_array[]")
        end = common.index("const char *sps_format_description_string_array[]", start)
        (cls.build / "sample_size.inc").write_text(common[start:end])
        subprocess.run(["cc", "-Wall", "-Werror", "-std=gnu11", "-O2", "-pthread",
                        "-I", str(cls.build), "-I", str(SPS), str(HERE / "ssba_writer.c"),
                        "-o", str(cls.writer)], check=True, timeout=30, cwd=cls.build,
                       env={**os.environ, "TMPDIR":str(cls.build),
                            "CLANG_MODULE_CACHE_PATH":str(cls.build / "cache")})

    def setUp(self):
        self.path = self.build / self._testMethodName
        os.mkfifo(self.path, 0o600)
        self.addCleanup(self.path.unlink)
        self.fd = os.open(self.path, os.O_RDWR | os.O_NONBLOCK)
        self.addCleanup(os.close, self.fd)

    def drain(self):
        data = bytearray()
        while True:
            try:
                data.extend(os.read(self.fd, 65536))
            except BlockingIOError:
                return bytes(data)

    def wire(self, mode="normal"):
        subprocess.run([self.writer, self.path, mode], check=True, timeout=3, cwd=self.build)
        return self.drain()

    def test_fifo_marker_and_clock_fields(self):
        wire = self.wire()
        self.assertEqual(len(wire), 7 * 40 + 56)
        self.assertEqual(int.from_bytes(wire[24:28], sys.byteorder), 0x04177009)
        pcm = bytes(range(24))
        expected = [
            Record(pcm[:8], None, 0, False, False, 0xfffffffe, False),
            Record(pcm, 2**64-1, 2**32-1, False, False, 0xffffffff, False),
            Record(b"", None, 0, True, False, 0, False),
            Record(pcm[:16], 0, 0, False, False, 1, False),
            Record(b"", None, 0, True, True, 2, False),
            Record(pcm[:8], 1234567890123, 77, False, False, 3, False),
            Record(b"", None, 0, False, True, 4, False),
        ]
        for width in (1, 7, 37, 40, 41, 96, len(wire)):
            reader = BlockAudioReader()
            result = [record for i in range(0, len(wire), width)
                      for record in reader.feed(wire[i:i+width])]
            self.assertEqual(result, expected)

    def test_header_corruption_and_deleted_record(self):
        wire = bytearray(self.wire())
        for damaged in (wire[:48] + wire[112:], wire):
            if damaged is wire:
                damaged[48+16] ^= 0x10
            records = BlockAudioReader().feed(damaged)
            self.assertEqual([r.sequence for r in records], [0xfffffffe, 0, 1, 2, 3, 4])
            self.assertTrue(records[1].flush)
            self.assertEqual([r.sequence for r in records if r.discontinuity], [0])

    def test_terminated_writer_partial_payload_and_reopen(self):
        reader = BlockAudioReader()
        with subprocess.Popen([self.writer, self.path, "blocked"], cwd=self.build) as writer:
            try:
                with selectors.DefaultSelector() as selector:
                    selector.register(self.fd, selectors.EVENT_READ)
                    self.assertTrue(selector.select(3))
                prefix = os.read(self.fd, 47)
                self.assertEqual(prefix[:4], b"SSBA")
            finally:
                writer.terminate()
                writer.wait(timeout=3)
        self.assertLess(writer.returncode, 0)
        partial = prefix + self.drain()
        self.assertLess(len(partial), 40 + 2**21)
        self.assertEqual(reader.feed(partial), [])
        # No reader reset or EOF. Recover on the first *validated* header,
        # carrying the discontinuity forward, then clear it immediately.
        wire = self.wire()
        self.assertEqual(reader.feed(wire[:39]), [])
        result = reader.feed(wire[39:])
        self.assertEqual(len(result), 7)
        self.assertEqual(result[0].pcm, bytes(range(8)))
        self.assertEqual([r.discontinuity for r in result], [True] + [False] * 6)

    def test_wrong_pcm_format(self):
        wire = self.wire("s16")
        self.assertEqual(int.from_bytes(wire[24:28], sys.byteorder), 0x04177003)
        with self.assertRaisesRegex(ValueError, "48000 Hz stereo S32_LE"):
            BlockAudioReader().feed(wire)


if __name__ == "__main__":
    unittest.main()
