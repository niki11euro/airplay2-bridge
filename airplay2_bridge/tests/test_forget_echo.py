"""Private pairing cleanup and conservative radio-only startup checks."""
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from controls import Home, SENDSPIN_ENTITY
from directmanager import DirectManager, forget_echo
from directnetwork import LOOPBACK


class ForgetEcho(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.folder = self.base / "direct"
        self.folder.mkdir(mode=0o700)
        self.client = "a" * 43
        self.other = "b" * 43
        self.pin = dict(service="old-speaker", client_id=self.client)
        self.store = dict(records={cid: dict(client_id=cid, psk="fixture", psk_id="fixture-id")
                                   for cid in (self.client, self.other)},
                          staged_pairing_psks={self.other: {"future": True}},
                          trusted_unpaired_clients={self.other: {}}, extra={"test": [1, 2]})
        self.profile = dict(version=2, entities=["media_player.radio", SENDSPIN_ENTITY],
                            server="c" * 43, delay_ms=440, codec="l16")
        self.write("echo.json", self.pin)
        self.write("pairings.json", self.store)
        self.write("default.json", self.profile)
        (self.folder / "player.key").write_bytes(bytes(range(32)))

    def write(self, name, data):
        path = self.folder / name
        path.write_text(json.dumps(data))
        path.chmod(0o600)

    def snapshot(self):
        return {p.name: p.read_bytes() for p in self.folder.iterdir()}

    def test_selective_atomic_removal_and_repeat(self):
        self.store["staged_pairing_psks"][self.client] = {"pending": True}
        self.store["trusted_unpaired_clients"][self.client] = {"client_id": self.client}
        self.write("pairings.json", self.store)
        before = self.snapshot()
        self.assertTrue(forget_echo(self.folder))
        after = self.snapshot()
        self.assertEqual(set(after), set(before) - {"echo.json"})
        for name in ("default.json", "player.key"):
            self.assertEqual(after[name], before[name])
        for key in ("records", "staged_pairing_psks", "trusted_unpaired_clients"):
            del self.store[key][self.client]
        self.assertEqual(json.loads(after["pairings.json"]), self.store)
        self.assertEqual((self.folder / "pairings.json").stat().st_mode & 0o777, 0o600)
        self.assertFalse(forget_echo(self.folder))
        self.assertEqual(self.snapshot(), after)

    def test_no_profile_or_pairings_and_no_pin(self):
        self.assertFalse(forget_echo(self.base / "missing"))
        (self.folder / "default.json").unlink()
        (self.folder / "pairings.json").unlink()
        self.assertTrue(forget_echo(self.folder))
        self.write("pairings.json", self.store)
        before = self.snapshot()
        self.assertFalse(forget_echo(self.folder))
        self.assertEqual(self.snapshot(), before)

    def test_refuse_dual_or_ambiguous_profile(self):
        for profile in (dict(self.profile, version=1, echo=self.pin), dict(self.profile, version=3),
                        dict(self.profile, echo=self.pin), dict(self.profile, version=2.0), {}):
            self.write("default.json", profile)
            before = self.snapshot()
            with self.assertRaises(ValueError):
                forget_echo(self.folder)
            self.assertEqual(self.snapshot(), before)

    def test_reject_ambiguous_or_damaged_records_before_unlink(self):
        for records in ([], {self.client: {}}, {self.client: {"client_id": self.other}},
                        {self.other: {"client_id": self.client}}):
            self.write("pairings.json", dict(records=records))
            before = self.snapshot()
            with self.assertRaises(ValueError):
                forget_echo(self.folder)
            self.assertEqual(self.snapshot(), before)
        self.write("pairings.json", self.store)
        for raw in ('{"records":{}, "records":{}}', 'null', '[]', '{'):
            (self.folder / "pairings.json").write_text(raw)
            before = self.snapshot()
            with self.assertRaises(ValueError):
                forget_echo(self.folder)
            self.assertEqual(self.snapshot(), before)

    def test_invalid_pin_is_not_logged_or_removed(self):
        self.write("echo.json", {"client_id": self.client})
        before = self.snapshot()
        with self.assertNoLogs("bridge.direct"), self.assertRaises(ValueError) as err:
            forget_echo(self.folder)
        self.assertNotIn(self.client, str(err.exception))
        self.assertEqual(self.snapshot(), before)

    def test_refuse_symlinks_hardlinks_and_unsafe_permissions(self):
        for filename in ("pairings.json", "echo.json", "default.json"):
            path = self.folder / filename
            other = path.rename(self.base / filename)
            for link in (os.symlink, os.link):
                link(other, path)
                before = self.snapshot()
                with self.assertRaises((ValueError, OSError)):
                    forget_echo(self.folder)
                self.assertEqual(self.snapshot(), before)
                path.unlink()
            other.rename(path)
            path.chmod(0o644)
            with self.assertRaises(ValueError):
                forget_echo(self.folder)
            path.chmod(0o600)

    def test_failed_replace_preserves_both_files(self):
        before = self.snapshot()
        with patch("directmanager.os.replace", side_effect=OSError), self.assertRaises(OSError):
            forget_echo(self.folder)
        self.assertEqual(self.snapshot(), before)

    def test_retry_after_interrupted_unlink(self):
        with patch("migration._remove", side_effect=OSError), self.assertRaises(OSError):
            forget_echo(self.folder)
        before = self.snapshot()
        self.assertIn("echo.json", before)
        self.assertNotIn(self.client, json.loads(before["pairings.json"])["records"])
        self.assertTrue(forget_echo(self.folder))
        del before["echo.json"]
        self.assertEqual(self.snapshot(), before)


class SourceAvailability(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory())) / "direct"
        self.radio = "media_player.radio"
        self.home = Home("fixture")
        self.home.states[self.radio] = dict(s="idle")
        self.home.ready.set()
        self.runtime = SimpleNamespace(home=self.home, companion=None)
        self.store = SimpleNamespace(devices={"radio": dict(entity=self.radio)})
        self.manager = DirectManager(self.runtime, self.store, LOOPBACK, self.folder)

    def test_missing_virtual_requires_initial_snapshot_and_radio_only(self):
        self.home.ready.clear()
        self.assertFalse(self.manager._sources_free(automatic=True))
        self.assertFalse(self.manager._sources_free())
        self.home.ready.set()
        self.assertTrue(self.manager._sources_free(automatic=True))
        self.store.devices["echo"] = dict(entity="media_player.echo")
        self.home.states["media_player.echo"] = dict(s="idle")
        dual = DirectManager(self.runtime, self.store, LOOPBACK, self.folder)
        self.assertFalse(dual._sources_free(automatic=True))
        self.home.states[SENDSPIN_ENTITY] = dict(s="unavailable")
        self.assertTrue(dual._sources_free(automatic=True))

    def test_reject_unknown_busy_grouped_or_missing_physical(self):
        for key in (self.radio, SENDSPIN_ENTITY):
            for state in ({}, dict(s="unknown"), dict(s="playing"), dict(s="paused"),
                          dict(s="idle", a={"group_members": [key, "media_player.other"]}),
                          dict(s="unavailable", a={"group_members": ["media_player.other"]})):
                self.home.states = {self.radio: dict(s="idle"), key: state}
                self.assertFalse(self.manager._sources_free(automatic=True))
        for states in ({}, {SENDSPIN_ENTITY: dict(s="idle")}, {self.radio: dict(s="unavailable")}):
            self.home.states = states
            self.assertFalse(self.manager._sources_free(automatic=True))
