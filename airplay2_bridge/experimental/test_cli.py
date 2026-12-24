"""Safety boundaries around the offline / explicit renderer modes."""
from directnetwork import LOOPBACK, PRIVATE_LANS, SSDP_GROUP

NON_LAN = SSDP_GROUP  # multicast must never be treated as a LAN renderer

from contextlib import redirect_stdout, redirect_stderr
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from . import test_dlna_control as fixture
from .__main__ import args_for, run, stored_identity
from .dlna_control import DlnaError


class Cli(unittest.IsolatedAsyncioTestCase):
    async def test_unarmed_query_never_starts_or_registers(self):
        radio = fixture.TestDlnaControl()
        await radio.asyncSetUp()
        self.addAsyncCleanup(radio.server.close)
        params=args_for(["--description",radio.url,"--observe-seconds","1"])
        with patch("experimental.__main__.player",side_effect=AssertionError("unexpected registration")), \
             redirect_stdout(io.StringIO()) as status:
            await run(params)
        self.assertIn("STOPPED",status.getvalue())
        self.assertEqual(radio.actions,["GetTransportInfo"])

    def test_requires_an_explicit_arm_and_local_targets(self):
        with redirect_stderr(io.StringIO()):
            for bad in (["--arm"],["--arm","--observe-seconds","5"],["--pair"]):
                with self.assertRaises(SystemExit):
                    args_for(["--description",f"http://{LOOPBACK}:8000/radio",*bad])
            with self.assertRaises(DlnaError):
                args_for(["--description",f"http://{NON_LAN}:80/radio"])
            with self.assertRaises(DlnaError):
                args_for(["--description",f"http://{PRIVATE_LANS[-1][3]}:8000/desc",
                          "--arm","--bind",str(PRIVATE_LANS[-1][2]),"--server",f"ws://{NON_LAN}:8200/sendspin",
                          "--state-dir","test","--output-delay-ms","0"])

    def test_local_identity_survives_restart(self):
        with tempfile.TemporaryDirectory() as td:
            state = Path(td)/"test"
            self.assertEqual(stored_identity(state).public_bytes,stored_identity(state).public_bytes)
            self.assertEqual((state/"player.key").stat().st_mode & 0o077,0)
