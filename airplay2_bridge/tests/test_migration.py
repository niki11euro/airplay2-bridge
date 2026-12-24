"""Use disposable private directories only. All credentials are dummy fixtures."""
from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch

import migration


class FirstImport(unittest.TestCase):
    def setUp(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.data, self.config = tmp / "data", tmp / "config"
        self.data.mkdir()
        self.src = self.config / "import-v1"
        for folder in ("direct-sendspin", "sendspin-test"):
            (self.src / folder).mkdir(mode=0o700, parents=True)
        self.src.chmod(0o700)
        self.options = self.data / "options.json"
        self.sums = self.src / "SHA256SUMS"
        base = dict(echo=dict(name="A", latency_ms=27), radio=dict(name="B", latency_ms=-205))
        flags = dict(buffer_correction=True, buffer_diagnostics=False, adaptive_timing=True)
        self.opts = dict(migrate_once=True, sendspin_entity="media_player.c",
                         echo=dict(base["echo"], entity="media_player.a"),
                         radio=dict(base["radio"], entity="media_player.b"))
        self.options.write_text(json.dumps(self.opts))
        self.bridge = dict(base=base, revision=5, settings=flags, defaults=flags,
                           devices=dict(base, echo=dict(name="Other", latency_ms=-19)))
        echo = dict(client_id="a" * 43, service="example")
        self.entries = {
            "bridge.json": self.bridge,
            "direct-sendspin/echo.json": echo,
            "direct-sendspin/default.json": dict(version=1, server="b" * 43, echo=echo,
                entities=["media_player.a", "media_player.b", "media_player.c"],
                codec="l16", delay_ms=240),
            "direct-sendspin/player.key": bytes(range(32)),
            "direct-sendspin/pairings.json": dict(records={
                echo["client_id"]: dict(client_id=echo["client_id"], psk="dummy", psk_id="dummy-id")}),
            "sendspin-test/player.key": bytes(range(32, 64)),
            "sendspin-test/profile.json": dict(version=1, enabled=True, direct=True, codec="l16",
                delay_ms=240, renderer="media_player.b", player="c" * 43),
        }
        self.contents = {k: v if isinstance(v, bytes) else json.dumps(v).encode()
                         for k, v in self.entries.items()}
        for name, content in self.contents.items():
            path = self.src / name
            path.write_bytes(content)
            path.chmod(0o600)
        self.sign()

    def sign(self):
        self.sums.write_text("".join(
            hashlib.sha256((self.src / name).read_bytes()).hexdigest() + "  ./" + name + "\n"
            for name in sorted(self.entries)))
        self.sums.chmod(0o600)

    def transfer(self):
        return migration.migrate(self.data, self.config)

    def reject(self):
        with self.assertRaises((ValueError, OSError, KeyError)):
            self.transfer()
        self.assertEqual(list(self.data.iterdir()), [self.options])
        self.assertTrue(self.src.exists())

    def test_exact_copy_modes_scoped_cleanup_and_restart(self):
        other = self.config / "unrelated"
        other.write_text("keep")
        self.assertTrue(self.transfer())
        self.assertEqual(other.read_text(), "keep")
        self.assertFalse(self.src.exists())
        self.assertEqual(json.loads(self.options.read_bytes()), self.opts)
        for name, contents in self.contents.items():
            path = self.data / name
            self.assertEqual(path.read_bytes(), contents)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            if "/" in name:
                self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
        self.assertFalse(self.transfer())
        (self.data / "bridge.json").write_text("new state")
        self.src.mkdir(mode=0o700)
        self.assertFalse(self.transfer())
        self.assertEqual((self.data / "bridge.json").read_text(), "new state")
        self.assertTrue(self.src.exists())

    def test_explicit_opt_in_and_absent_source(self):
        for value in (False, 1, "true", None):
            self.options.write_text(json.dumps(dict(self.opts, migrate_once=value)))
            self.assertFalse(self.transfer())
        self.options.write_text("{}")
        self.assertFalse(self.transfer())
        self.options.write_text(json.dumps(self.opts))
        self.src.rename(self.config / "elsewhere")
        self.assertFalse(self.transfer())

    def test_existing_or_symlink_target_is_never_used(self):
        for name in ("bridge.json", "direct-sendspin", "sendspin-test", "bridge.tmp"):
            link = self.data / name
            link.symlink_to(self.config / "missing")
            self.assertFalse(self.transfer())
            self.assertTrue(link.is_symlink())
            link.unlink()
        self.assertTrue(self.sums.exists())

    def test_private_modes_and_owner(self):
        for path in (self.src, self.src / "direct-sendspin", self.sums,
                     self.src / "bridge.json", self.src / "sendspin-test/player.key"):
            mode = stat.S_IMODE(path.stat().st_mode)
            path.chmod(mode | 0o040)
            self.reject()
            path.chmod(mode)
        with patch("migration.os.geteuid", return_value=os.geteuid() + 1):
            self.reject()

    def test_symlinks_hardlinks_and_special_files(self):
        for path in (self.src, self.src / "sendspin-test", self.sums,
                     self.src / "direct-sendspin/player.key"):
            other = self.config / "private"
            path.rename(other)
            path.symlink_to(other)
            self.reject()
            path.unlink()
            other.rename(path)
        other = self.config / "private"
        os.link(self.sums, other)
        self.reject()
        other.unlink()
        self.sums.unlink()
        os.mkfifo(self.sums, 0o600)
        self.reject()

    def test_manifest_strict_paths_counts_and_checksums(self):
        text = self.sums.read_text()
        for bad in (text.replace("./", "../", 1), text + text, text.splitlines()[0],
                    text.replace("bridge.json", "options.json"), "0" * 64 + "  /elsewhere"):
            self.sums.write_text(bad)
            self.reject()
        self.sums.write_text(text)
        (self.src / "bridge.json").write_bytes(b"{}")
        self.reject()

    def test_wrong_shape_unknown_and_missing_files(self):
        path = self.src / "direct-sendspin/extra"
        path.write_text("not ours")
        self.reject()
        path.unlink()
        path = self.src / "sendspin-test/player.key"
        path.write_bytes(bytes(31))
        self.sign()
        self.reject()
        path.unlink()
        self.reject()

    def test_changed_supervisor_options_guard_overrides(self):
        for change in (dict(echo=dict(self.opts["echo"], latency_ms=6)),
                       dict(sendspin_entity="media_player.d"), dict(buffer_correction=False)):
            self.options.write_text(json.dumps(dict(self.opts, **change)))
            self.reject()

    def test_inconsistent_profile_even_with_recomputed_hash(self):
        name = "sendspin-test/profile.json"
        (self.src / name).write_text(json.dumps(dict(self.entries[name], delay_ms=241)))
        self.sign()
        self.reject()

    def test_partial_write_rollback_and_retry(self):
        sync = os.fsync
        count = 0

        def fail(fd):
            nonlocal count
            count += 1
            if count == 5:
                raise OSError("simulated write failure")
            sync(fd)

        with patch("migration.os.fsync", side_effect=fail):
            self.reject()
        self.assertTrue(self.transfer())

    def test_no_truncation_if_destination_appears_during_copy(self):
        writer = migration._write
        late = self.data / "bridge.json"

        def race(parent, name, content, undo):
            if name == "bridge.json":
                late.write_bytes(b"new")
            writer(parent, name, content, undo)

        with patch("migration._write", side_effect=race), self.assertRaises(FileExistsError):
            self.transfer()
        self.assertEqual(late.read_bytes(), b"new")
        self.assertEqual(set(self.data.iterdir()), {self.options, late})
        self.assertTrue(self.sums.exists())

    def test_interrupted_transaction_never_starts_partially(self):
        guard = self.data / migration.PENDING
        guard.write_bytes(self.sums.read_bytes())
        guard.chmod(0o600)
        (self.data / "direct-sendspin").mkdir(mode=0o700)
        with self.assertRaises(FileNotFoundError):
            self.transfer()
        self.assertTrue(self.sums.exists())

    def test_interrupted_cleanup_resumes_without_rewriting(self):
        unlink = os.unlink
        for fail_at in ("player.key", "SHA256SUMS"):
            def fail(name, **kwargs):
                if name == fail_at:
                    raise PermissionError
                unlink(name, **kwargs)

            with patch("migration.os.unlink", side_effect=fail), self.assertRaises(PermissionError):
                self.transfer()
            self.assertTrue((self.data / migration.PENDING).exists())
            for name, contents in self.contents.items():
                self.assertEqual((self.data / name).read_bytes(), contents)
        with patch("migration._write", side_effect=AssertionError):
            self.assertTrue(self.transfer())
        self.assertFalse(self.src.exists())
        self.assertFalse((self.data / migration.PENDING).exists())
        self.assertFalse(self.transfer())

    def test_cleanup_refuses_to_delete_if_destination_changed(self):
        with patch("migration.os.unlink", side_effect=PermissionError), self.assertRaises(PermissionError):
            self.transfer()
        (self.data / "bridge.json").write_text("different")
        with self.assertRaises(ValueError):
            self.transfer()
        self.assertTrue(self.sums.exists())
        self.assertEqual((self.data / "bridge.json").read_text(), "different")

    def test_cli_no_error_details(self):
        out = io.StringIO()
        with (patch("migration.migrate", side_effect=OSError("sensitive-example")),
              redirect_stdout(out), redirect_stderr(out)):
            self.assertEqual(migration.main(), 1)
        self.assertNotIn("sensitive-example", out.getvalue())


if __name__ == "__main__":
    unittest.main()
