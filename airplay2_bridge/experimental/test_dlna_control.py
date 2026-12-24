"""UPnP fixtures only. The test server and every connection use IPv4 loopback."""
from ipaddress import IPv4Address, IPv6Address
from directnetwork import LOOPBACK, SSDP_GROUP

OTHER_LOOPBACK = str(IPv4Address(LOOPBACK) + 1)
NON_LAN = SSDP_GROUP  # multicast must never be treated as a LAN renderer

import asyncio
from uuid import UUID
import unittest
from unittest.mock import patch
from xml.etree import ElementTree as ET

from aiohttp import web
from aiohttp.test_utils import TestServer

from experimental.dlna_control import DlnaBusy, DlnaControl, DlnaError


SOAP = "http://schemas.xmlsoap.org/soap/envelope/"
AVT = "urn:schemas-upnp-org:service:AVTransport:1"
UDN = f"uuid:{UUID(int=1)}"


class TestDlnaControl(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.state = "STOPPED"
        self.track = self.media = ""
        self.actions = []
        self.fault = self.redirect = self.swap = None
        self.base = ""
        self.model = "<modelName>DigitRadio580</modelName>"
        self.udn = f"<UDN>{UDN}</UDN>"
        self.after_set = []
        self.pending_states = []
        self.rel_time = None
        self.control = "av"
        app = web.Application()
        app.router.add_get("/device/desc.xml", self.description)
        app.router.add_post("/device/av", self.action)
        app.router.add_route("*", "/redirect", self.redirected)
        self.server = TestServer(app, host=LOOPBACK)
        await self.server.start_server()
        self.addAsyncCleanup(self.server.close)
        self.url = str(self.server.make_url("/device/desc.xml"))
        self.stream = str(self.server.make_url("/unique-token_1.mp3"))

    async def redirected(self, request):
        self.actions.append("redirected")
        return web.Response()

    async def description(self, request):
        if self.redirect == "GET":
            raise web.HTTPFound("/redirect")
        return web.Response(text=f"""<root xmlns="urn:schemas-upnp-org:device-1-0">
            {self.base}<device>{self.model}{self.udn}<serviceList>
            <service><serviceType>urn:schemas-upnp-org:service:RenderingControl:1</serviceType>
            <controlURL>/unused</controlURL></service>
            <service><serviceType>{AVT}</serviceType><controlURL>{self.control}</controlURL></service>
            </serviceList></device></root>""", content_type="text/xml")

    async def action(self, request):
        body = ET.fromstring(await request.read()).find(f"{{{SOAP}}}Body")[0]
        action = body.tag.split("}")[-1]
        self.actions.append(action)
        self.assertEqual(body.tag, f"{{{AVT}}}{action}")
        self.assertEqual(request.headers["SOAPAction"], f'"{AVT}#{action}"')
        self.assertEqual(body[0].tag, "InstanceID")
        self.assertEqual(body[0].text, "0")
        if self.redirect == "POST":
            raise web.HTTPTemporaryRedirect("/redirect")
        if self.fault == action:
            return web.Response(text=f'<s:Envelope xmlns:s="{SOAP}"><s:Body>'
                                f'<s:Fault><faultstring>{self.stream}</faultstring></s:Fault>'
                                '</s:Body></s:Envelope>')
        content = ""
        if action == "GetTransportInfo":
            if self.pending_states:
                self.state, replacement = self.pending_states.pop(0)
                if replacement is not None:
                    self.track = self.media = replacement
            content = (f"<CurrentTransportState>{self.state}</CurrentTransportState>"
                       "<CurrentTransportStatus>OK</CurrentTransportStatus><CurrentSpeed>1</CurrentSpeed>")
        elif action == "SetAVTransportURI":
            self.metadata = body.findtext("CurrentURIMetaData")
            self.media = self.track = self.swap or body.findtext("CurrentURI")
            self.state = "STOPPED"
            self.pending_states = list(self.after_set)
        elif action == "GetMediaInfo":
            content = f"<CurrentURI>{self.media}</CurrentURI>"
        elif action == "GetPositionInfo":
            content = f"<TrackURI>{self.track}</TrackURI>"
            if self.rel_time is not None:
                content += f"<RelTime>{self.rel_time}</RelTime>"
        elif action == "Play":
            self.assertEqual(body.findtext("Speed"),"1")
            self.state = "PLAYING"
        elif action == "Stop":
            self.state = "STOPPED"
        else:
            self.fail("Unexpected command")
        return web.Response(text=f'<s:Envelope xmlns:s="{SOAP}"><s:Body>'
                            f'<u:{action}Response xmlns:u="{AVT}">{content}</u:{action}Response>'
                            '</s:Body></s:Envelope>',content_type="text/xml")

    async def test_idle_only_and_stop_once(self):
        for state in ("STOPPED","NO_MEDIA_PRESENT"):
            self.state = state
            self.actions.clear()
            async with DlnaControl(self.url) as device:
                await device.start(self.stream)
                self.assertEqual(self.media, self.stream)
                self.assertEqual(self.metadata,"")
                self.assertTrue(await device.stop_if_ours())
                self.assertFalse(await device.stop_if_ours())
            self.assertEqual(self.actions, ["GetTransportInfo","SetAVTransportURI",
                "GetTransportInfo","GetMediaInfo","Play","GetTransportInfo",
                "GetPositionInfo","GetMediaInfo","Stop"])

    async def test_l16_metadata_advertises_only_the_live_pcm_stream(self):
        stream = self.stream.replace(".mp3",".l16")
        async with DlnaControl(self.url, expected_model="DigitRadio580") as device:
            await device.start(stream)
            self.assertEqual(self.media, stream)
            didl = ET.fromstring(self.metadata)
            ns = "{urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/}"
            self.assertEqual(didl.tag,ns+"DIDL-Lite")
            item = didl.find(ns+"item")
            self.assertEqual(item.findtext("{urn:schemas-upnp-org:metadata-1-0/upnp/}class"),
                             "object.item.audioItem.audioBroadcast")
            self.assertEqual(len(item.findall(ns+"res")),1)
            resource = item.find(ns+"res")
            self.assertEqual(resource.text,stream)
            self.assertEqual(resource.attrib,dict(
                sampleFrequency="48000",bitsPerSample="16",nrAudioChannels="2",
                protocolInfo="http-get:*:audio/L16;rate=48000;channels=2:DLNA.ORG_PN=LPCM"))
            self.assertTrue(await device.stop_if_ours())

    async def test_exact_model_must_belong_to_device_owning_service(self):
        correct = self.model
        unrelated = f"<deviceList><device>{correct}</device></deviceList>"
        for self.model in ("", correct*2, "<modelName>digitradio580</modelName>",
                           "<modelName>Other</modelName>"+unrelated):
            with self.assertRaises(DlnaError):
                async with DlnaControl(self.url,expected_model="DigitRadio580") as device:
                    await device.start(self.stream)
        self.model = correct
        async with DlnaControl(self.url, expected_model="DigitRadio580") as device:
            self.model = "<modelName>Other</modelName>"
            with self.assertRaises(DlnaError):
                await device.start(self.stream)
        self.assertEqual(self.actions,[])

    async def test_udn_must_identify_the_single_device_owning_avtransport(self):
        correct = self.udn
        unrelated = f"<deviceList><device>{correct}</device></deviceList>"
        other = f"<UDN>{UDN[:-1]}2</UDN>"
        for self.udn in ("", "<UDN/>", correct * 2, other, other + unrelated):
            with self.subTest(udn=self.udn), self.assertRaisesRegex(DlnaError, "identity mismatch"):
                async with DlnaControl(self.url, expected_udn=UDN):
                    self.fail("Mismatched renderer accepted")
        self.udn = correct
        async with DlnaControl(self.url, expected_model="DigitRadio580", expected_udn=UDN) as device:
            self.udn = other
            with self.assertRaisesRegex(DlnaError, "identity mismatch"):
                await device.start(self.stream)
        self.assertEqual(self.actions, [])

    async def test_wait_for_own_transition_and_check_uri_before_play(self):
        self.after_set = [("TRANSITIONING", None), ("TRANSITIONING", None), ("STOPPED", None)]
        async with DlnaControl(self.url, expected_model="DigitRadio580", expected_udn=UDN.upper()) as device:
            await device.start(self.stream)
            self.assertEqual(self.actions, ["GetTransportInfo", "SetAVTransportURI",
                                           "GetTransportInfo", "GetTransportInfo", "GetTransportInfo",
                                           "GetMediaInfo", "Play"])
            self.assertTrue(await device.stop_if_ours())

    async def test_transition_timeout_never_claims_playback(self):
        # A single scripted state lasts indefinitely. Shorten only the control's
        # deadline, leaving aiohttp and the event loop on their real clocks.
        self.after_set = [("TRANSITIONING", None)]
        async with DlnaControl(self.url) as device, asyncio.timeout(2):
            with patch("experimental.dlna_control.asyncio", wraps=asyncio) as clock:
                clock.timeout.side_effect = lambda seconds: asyncio.timeout(.2)
                with self.assertRaises(TimeoutError):
                    await device.start(self.stream)
                clock.timeout.assert_called_once_with(5)
            self.state = "PLAYING"
            self.assertFalse(await device.stop_if_ours())
        self.assertEqual(self.actions[:2], ["GetTransportInfo", "SetAVTransportURI"])
        self.assertGreater(len(self.actions), 2)
        self.assertEqual(set(self.actions[2:]), {"GetTransportInfo"})

    async def test_interference_during_transition_cannot_trigger_play_or_stop(self):
        foreign = str(self.server.make_url("/other.mp3"))
        for state, replacement in (("STOPPED", foreign), ("PLAYING", foreign),
                                   ("PLAYING", None), ("PAUSED_PLAYBACK", None)):
            with self.subTest(state=state, replacement=replacement):
                self.state = "STOPPED"
                self.actions.clear()
                self.after_set = [("TRANSITIONING", None), (state, replacement)]
                async with DlnaControl(self.url) as device:
                    with self.assertRaises(DlnaBusy):
                        await device.start(self.stream)
                    self.assertFalse(await device.stop_if_ours())
                expected = ["GetTransportInfo", "SetAVTransportURI", "GetTransportInfo", "GetTransportInfo"]
                if state == "STOPPED":
                    expected.append("GetMediaInfo")
                self.assertEqual(self.actions, expected)

    async def test_position_requires_own_track_and_parseable_relative_time(self):
        async with DlnaControl(self.url) as device:
            self.assertIsNone(await device.position())
            self.assertEqual(self.actions,[])
            await device.start(self.stream)
            for self.rel_time, seconds in (("00:00:00",0.),("1:01:02.375",3662.375),
                                           ("00:02:09.2",129.2),("102:00:00",367200.)):
                self.assertEqual(await device.position(),seconds)
            for self.rel_time in (None,"","NOT_IMPLEMENTED","00:60:00","0:99:70",
                                  "00:00:60.00","00:02:01.x","01:12","-0:01:00"):
                self.assertIsNone(await device.position())
            self.rel_time = "00:00:09.5"
            self.track = self.stream + ".other"
            self.assertIsNone(await device.position())
            self.track = self.stream
            self.fault = "GetPositionInfo"
            self.assertIsNone(await device.position())
            self.fault = None
            self.assertTrue(await device.stop_if_ours())
            self.assertIsNone(await device.position())

    async def test_refuse_takeover_and_recheck_before_play(self):
        async with DlnaControl(self.url) as device:
            for self.state in ("PLAYING","PAUSED_PLAYBACK","TRANSITIONING","RECORDING","UNKNOWN"):
                with self.assertRaises(DlnaBusy):
                    await device.start(self.stream)
            self.assertEqual(self.actions, ["GetTransportInfo"]*5)
            self.state = "STOPPED"
            self.swap = self.stream + ".other"
            with self.assertRaises(DlnaBusy):
                await device.start(self.stream)
            self.assertFalse(await device.stop_if_ours())
        self.assertNotIn("Play", self.actions)
        self.assertNotIn("Stop", self.actions)

    async def test_stop_requires_both_exact_uris_and_fails_closed(self):
        for field in ("media","track","fault"):
            self.state = "STOPPED"
            async with DlnaControl(self.url) as device:
                await device.start(self.stream)
                if field == "fault":
                    self.fault = "GetMediaInfo"
                    with self.assertRaises(DlnaError) as error:
                        await device.stop_if_ours()
                    self.assertNotIn(self.stream, str(error.exception))
                else:
                    setattr(self,field,self.stream + ".other")
                    self.assertFalse(await device.stop_if_ours())
        self.assertNotIn("Stop", self.actions)

    async def test_reject_foreign_service_urls_and_redirects(self):
        for self.control in (f"http://{OTHER_LOOPBACK}/av", f"//{OTHER_LOOPBACK}/av", f"http://user@{LOOPBACK}/av"):
            with self.assertRaises(DlnaError):
                async with DlnaControl(self.url):
                    self.fail("Unsafe endpoint accepted")
        self.control = "av"
        self.base = f"<URLBase>http://{OTHER_LOOPBACK}/</URLBase>"
        with self.assertRaises(DlnaError):
            async with DlnaControl(self.url):
                self.fail("Foreign URLBase accepted")
        self.base = ""
        for self.redirect in ("GET","POST"):
            with self.assertRaises(DlnaError):
                async with DlnaControl(self.url) as device:
                    await device.start(self.stream)
        self.assertEqual(self.actions, ["GetTransportInfo"])

    async def test_reject_invalid_description_and_stream_addresses_locally(self):
        bad = (f"http://user:pass@{LOOPBACK}:8080/a.mp3", f"http://{NON_LAN}:80/a.mp3",
               "http://localhost:80/a.mp3", f"https://{LOOPBACK}:80/a.mp3",
               f"http://[{IPv6Address(1)}]:80/a.mp3", f"http://{LOOPBACK}:99999/a.mp3")
        for url in bad:
            with self.assertRaises(DlnaError):
                DlnaControl(url)
        async with DlnaControl(self.url) as device:
            for url in (*bad, self.stream + "?secret=1", self.url, f"http://{LOOPBACK}/no-port.mp3"):
                with self.assertRaises(DlnaError):
                    await device.start(url)
        self.assertEqual(self.actions, [])
