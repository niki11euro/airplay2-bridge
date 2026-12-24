"""Network discovery, legacy defaults and overrides with local fixtures only."""
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from bridge import ENDPOINTS, Room, Runtime
from controls import Home, SENDSPIN_ENTITY
from directnetwork import LOOPBACK, PRIVATE_LANS, SSDP_GROUP, SupervisorNetwork, lan_address, supervisor_network
from panel import Panel


def adapter(host, prefix=24, name="hassio"):
    return SimpleNamespace(name=name, ips=[SimpleNamespace(ip=str(host), network_prefix=prefix)])


class NetworkTests(unittest.TestCase):
    def test_from_private_ha_bridge_only(self):
        for lan in PRIVATE_LANS:
            with self.subTest(lan=lan), patch("directnetwork.ifaddr.get_adapters", return_value=[
                    adapter(lan[1], name="lan"), adapter(lan[257])]):
                network = supervisor_network()
                self.assertEqual(network, SupervisorNetwork(str(lan[257]), str(lan[258])))

    def test_missing_ambiguous_or_untrusted_bridge_cannot_authorize_ingress(self):
        lan = PRIVATE_LANS[0]
        for adapters in ([], [adapter(lan[1], name="lan")], [adapter(lan[1]), adapter(lan[257])],
                         [adapter(lan[2])], [adapter(lan[1], 32)], [adapter(LOOPBACK)]):
            with self.subTest(adapters=adapters), patch("directnetwork.ifaddr.get_adapters", return_value=adapters):
                with self.assertRaises(OSError):
                    supervisor_network()

    def test_lan_selection_uses_kernel_route_without_payload(self):
        with patch("directnetwork.socket.socket") as factory:
            sock = factory.return_value.__enter__.return_value
            sock.getsockname.return_value = (LOOPBACK, 0)
            self.assertEqual(lan_address(), LOOPBACK)
            sock.connect.assert_called_once_with((SSDP_GROUP, 1900))
            sock.sendto.assert_not_called()
            sock.send.assert_not_called()

    def test_legacy_slug_and_invalid_virtual_targets(self):
        self.assertEqual(Home("fixture").sendspin_entity, SENDSPIN_ENTITY)
        self.assertEqual(SENDSPIN_ENTITY.split(".")[1].split("_"), ["digitradio", "580", "sendspin", "test"])
        for name in ("", "sensor.other", "media_player.'", "media_player.unsafe/path"):
            with self.assertRaises(ValueError):
                Home("fixture", sendspin_entity=name)


class RouteTests(unittest.IsolatedAsyncioTestCase):
    async def test_custom_virtual_target_consistent_across_vban_panel_and_playback(self):
        lan = PRIVATE_LANS[-1]
        network = SupervisorNetwork(str(lan[1]), str(lan[2]))
        target = "media_player.test_output"
        home = Home("fixture", network=network, sendspin_entity=target)
        cfg = dict(name="Test", entity="media_player.physical", provider="vban_receiver--sample", latency_ms=0)
        with patch("bridge.Output") as output:
            room = Room("radio", cfg, home, Mock())
            output.assert_called_once_with(room.stream, ENDPOINTS["radio"][2], network.host)
        room.bind_companion(SimpleNamespace(direct=True))
        self.assertIn(target, home.rooms)
        self.assertNotIn(SENDSPIN_ENTITY, home.rooms)
        self.assertEqual(room.play_entity, target)
        rt = Runtime(home, Mock(), None)
        rt.rooms["radio"] = room
        store = SimpleNamespace(devices={"radio": cfg}, revision=0, settings={})
        panel = Panel(rt, store)
        panel.catalog = AsyncMock(return_value=[dict(name="Reserved", entity=target)])
        room.snapshot = Mock(return_value={})
        result = await panel.status()
        self.assertEqual(result["players"], [])
        self.assertEqual(result["devices"][0]["output_entity"], target)
        self.assertIs(panel.network, network)
