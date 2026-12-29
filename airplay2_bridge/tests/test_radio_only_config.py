"""Supervisor options and stored overrides for the optional first input."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from bridge import advertised_models, settings
from panel import Store, enabled_inputs


def options():
    return dict(echo=dict(name="First", entity="media_player.a",
                          provider="vban_receiver--first", latency_ms=35),
                radio=dict(name="Second", entity="media_player.b",
                           provider="vban_receiver--second", latency_ms=-50))


class InputSelection(unittest.TestCase):
    def test_default_and_strict_opt_out(self):
        opts = options()
        self.assertEqual(enabled_inputs(opts), ("echo", "radio"))
        for bad in (None, 0, "false"):
            with self.assertRaises(ValueError):
                enabled_inputs(dict(opts, echo_enabled=bad))
        opts.update(echo_enabled=False, echo_homepod_mini=True)
        opts["echo"].update(entity="", provider="")
        with patch.object(Path, "read_text", return_value=json.dumps(opts)):
            self.assertEqual(enabled_inputs(settings()), ("radio",))
        self.assertFalse(advertised_models(opts))
        opts["radio"]["provider"] = ""
        with patch.object(Path, "read_text", return_value=json.dumps(opts)):
            with self.assertRaises(ValueError):
                settings()

    def test_stored_overrides_survive_radio_only_mode_and_restart(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "bridge.json"
            opts = options()
            store = Store(opts, path)
            store.devices["echo"]["latency_ms"] = 81
            store.devices["radio"]["name"] = "Radio"
            store.save(store.devices, store.settings)
            one = dict(opts, echo_enabled=False)
            store = Store(one, path)
            self.assertEqual(list(store.devices), ["radio"])
            self.assertEqual(store.devices["radio"]["name"], "Radio")
            store.devices["radio"]["latency_ms"] = -59
            store.save(store.devices, store.settings)
            self.assertNotIn("provider", path.read_text())
            self.assertEqual(list(Store(one, path).devices), ["radio"])
            both = Store(opts, path)
            self.assertEqual(both.devices["echo"]["latency_ms"], 81)
            self.assertEqual(both.devices["radio"]["latency_ms"], -59)
