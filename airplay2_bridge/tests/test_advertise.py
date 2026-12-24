"""No network access. Exercise the real zeroconf records with a test-only responder."""
from directnetwork import ANY, PRIVATE_LANS

SAMPLE_HOST = str(PRIVATE_LANS[0][7])

import asyncio
import unittest
from unittest.mock import patch

from zeroconf import IPVersion

from advertise import Advertiser


def service(port, kind="_airplay", **changes):
    name = "Test A" if port == 7494 else "Test B"
    values = dict(service_type=kind + "._tcp", name=name, port=port, txt={"flags": "0x0"})
    values.update(changes)
    return values


class TestResponder:
    __test__ = False

    def __init__(self, interfaces, ip_version):
        self.interfaces = interfaces
        self.ip_version = ip_version
        self.events = []
        self.closed = False

    async def _event(self, what, info):
        await asyncio.sleep(0)
        self.events.append((what, info.name, info.port))

    async def async_register_service(self, info):
        return self._event("create", info)

    async def async_update_service(self, info):
        return self._event("refresh", info)

    async def async_unregister_service(self, info):
        return self._event("remove", info)

    async def async_close(self):
        self.closed = True


class AdvertiseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.zc = patch("advertise.AsyncZeroconf", TestResponder)
        self.zc.start()
        self.addCleanup(self.zc.stop)
        self.adv = await Advertiser(SAMPLE_HOST).start()
        self.addAsyncCleanup(self.adv.close)
        self.responder = self.adv._zc

    async def test_only_one_interface_and_exact_identity(self):
        record = service(7494, "_raop", name="AABBCCDDEEFF@Test A", txt={"ch":"2", "cn":"0,1"})
        await self.adv.publish(record)
        info = next(iter(self.adv._records.values()))
        self.assertEqual(self.responder.interfaces, [SAMPLE_HOST])
        self.assertEqual(self.responder.ip_version, IPVersion.V4Only)
        self.assertEqual(info.name, "AABBCCDDEEFF@Test A._raop._tcp.local.")
        self.assertEqual(info.properties, {b"ch": b"2", b"cn": b"0,1"})
        self.assertEqual(info.parsed_addresses(), [SAMPLE_HOST])

    async def test_mini_model_only_for_echo_on_both_services(self):
        from bridge import advertised_models
        models = advertised_models({"echo_homepod_mini": True})
        self.assertEqual(models, {7494: "AudioAccessory5,1"})
        async with Advertiser(SAMPLE_HOST, model_overrides=models) as adv:
            for port in (7494, 7594):
                for kind, field in (("_airplay", "model"), ("_raop", "am")):
                    for flags in ("0x0", "0x4"):
                        original = {field: "ShairportSync", "flags": flags, "pk": "unchanged"}
                        await adv.publish(service(port, kind, txt=original))
                        info = adv._records[(port, kind + "._tcp.local.")]
                        model = b"AudioAccessory5,1" if port == 7494 else b"ShairportSync"
                        self.assertEqual(info.properties, {
                            field.encode(): model, b"flags": flags.encode(), b"pk": b"unchanged"})
                        self.assertEqual(original[field], "ShairportSync")

    async def test_mini_disabled_and_old_settings(self):
        from bridge import advertised_models
        for config in ({}, {"echo_homepod_mini": False}):
            self.assertEqual(advertised_models(config), {})
            info = self.adv._info(service(7494, txt={"model": "ShairportSync"}))
            self.assertEqual(info.properties, {b"model": b"ShairportSync"})

    async def test_withdraw_one_room_only_and_restart(self):
        for port in (7494,7594):
            for kind in ("_raop", "_airplay"):
                self.adv.announce(service(port, kind))
        self.adv.remove(7494)
        await asyncio.gather(*self.adv._tasks)
        self.assertEqual(len(self.adv._records), 2)
        self.assertTrue(all(info.port == 7594 for info in self.adv._records.values()))
        self.assertFalse(any(op == "remove" and port == 7594 for op, _, port in self.responder.events))
        await self.adv.publish(service(7494))
        self.assertEqual(len(self.adv._records), 3)

    async def test_refresh_and_rename(self):
        await self.adv.publish(service(7494))
        await self.adv.publish(service(7494))
        await self.adv.publish(service(7494, txt={"flags": "0x2"}))
        await self.adv.publish(service(7494, name="Test C"))
        self.assertEqual([op for op, _, _ in self.responder.events],
                         ["create", "refresh", "remove", "create"])

    async def test_input_limits(self):
        for invalid in [service(0), service(70000), service(7494,"_ssh"), service(7494,name="")]:
            with self.assertRaises(ValueError):
                await self.adv.publish(invalid)
        with self.assertRaises(ValueError):
            Advertiser(ANY)
        await self.adv.publish(service(7494, name="A." + "ü"*40))
        name = self.responder.events[-1][1].removesuffix("._airplay._tcp.local.")
        self.assertNotIn(".",name)
        self.assertLessEqual(len(name.encode()),63)

    async def test_shutdown_ignores_late_callbacks(self):
        self.adv.announce(service(7494))
        await self.adv.close()
        self.adv.announce(service(7594))
        await asyncio.sleep(0)
        self.assertTrue(self.responder.closed)
        self.assertFalse(self.adv._records)
        self.assertFalse(self.adv._tasks)
