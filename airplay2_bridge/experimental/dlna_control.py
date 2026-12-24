"""Single-renderer UPnP AVTransport control. No discovery or volume commands.

The caller supplies a unique, per-session HTTP MP3 or L16 URI. Keep its stream
available during start() and call stop_if_ours() explicitly before closing.
The renderer protocol has no atomic check-and-set across control points.
"""
import asyncio
from ipaddress import IPv4Address
from directnetwork import LOOPBACK, PRIVATE_LANS
import re
from urllib.parse import urljoin, urlsplit
from xml.etree import ElementTree as ET

import aiohttp


_DEVICE = "{urn:schemas-upnp-org:device-1-0}"
_SOAP = "http://schemas.xmlsoap.org/soap/envelope/"
_AVT = "urn:schemas-upnp-org:service:AVTransport:"
_MAX_XML = 256 * 1024


class DlnaError(RuntimeError):
    """Deliberately omit endpoint, media URLs and device-supplied messages."""


class DlnaBusy(DlnaError):
    """Another transport state or URI prevents safe playback."""


def _validate(url, *, host=None, media=False, loopback=False):
    try:
        if not isinstance(url, str) or not re.fullmatch(r"[!-~]{1,2048}", url) or any(c in url for c in "\\?#"):
            raise ValueError
        parts = urlsplit(url)
        if parts.scheme != "http" or not re.fullmatch(r"[0-9.]+(?::[1-9][0-9]{0,4})?", parts.netloc):
            raise ValueError
        ip = IPv4Address(parts.hostname)
        if not (any(ip in net for net in PRIVATE_LANS) or (loopback and str(ip) == LOOPBACK)):
            raise ValueError
        if host is not None and parts.hostname != host:
            raise ValueError
        if media and (parts.port is None or not re.fullmatch(r"/[A-Za-z0-9_-]+\.(?:mp3|l16)", parts.path)):
            raise ValueError
        if parts.port == 0:  # accessing .port also rejects ports above 65535
            raise ValueError
        return parts.hostname
    except (TypeError, ValueError):
        raise DlnaError("Invalid local HTTP endpoint") from None


class _NoDTD(ET.TreeBuilder):
    def doctype(self, *args):
        raise DlnaError("Unsupported XML document")


def _field(node, key):
    fields = [child for child in node if child.tag in (key, node.tag.rpartition("}")[0] + "}" + key)]
    if len(fields) != 1 or len(fields[0]):
        raise DlnaError("Missing or ambiguous AVTransport response field")
    return fields[0].text or ""


def _metadata(uri):
    if not uri.endswith(".l16"):
        return ""
    didl = ET.Element("DIDL-Lite", {
        "xmlns": "urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/",
        "xmlns:dc": "http://purl.org/dc/elements/1.1/",
        "xmlns:upnp": "urn:schemas-upnp-org:metadata-1-0/upnp/"})
    item = ET.SubElement(didl, "item", id="1", parentID="0", restricted="1")
    ET.SubElement(item, "dc:title").text = "AirPlay Bridge"
    ET.SubElement(item, "upnp:class").text = "object.item.audioItem.audioBroadcast"
    ET.SubElement(item, "res", sampleFrequency="48000", nrAudioChannels="2", bitsPerSample="16",
                  protocolInfo="http-get:*:audio/L16;rate=48000;channels=2:DLNA.ORG_PN=LPCM").text = uri
    return ET.tostring(didl, encoding="unicode")


class DlnaControl:
    def __init__(self, description_url, *, expected_model=None, expected_udn=None):
        self._host = _validate(description_url, loopback=True)
        if expected_model is not None and (not isinstance(expected_model, str) or not expected_model.strip()):
            raise DlnaError("Invalid expected model")
        self._expected_model = expected_model
        self._expected_udn = expected_udn
        self._url = description_url
        self._client = self._ours = None
        self._lock = asyncio.Lock()

    async def _description(self):
        root = await self._xml("GET", self._url)
        services = [(device, s.findtext(_DEVICE+"serviceType"), s.findtext(_DEVICE+"controlURL"))
                    for device in root.iter(_DEVICE+"device")
                    for s in device.findall(_DEVICE+"serviceList/"+_DEVICE+"service")
                    if s.findtext(_DEVICE+"serviceType") in (_AVT+"1", _AVT+"2", _AVT+"3")]
        if root.tag != _DEVICE+"root" or len(services) != 1 or not services[0][2]:
            raise DlnaError("Expected one AVTransport service")
        device, service, path = services[0]
        if self._expected_model is not None:
            models = device.findall(_DEVICE+"modelName")
            if len(models) != 1 or len(models[0]) or models[0].text != self._expected_model:
                raise DlnaError("Renderer model mismatch")
        if self._expected_udn:
            ids = device.findall(_DEVICE+"UDN")
            if len(ids) != 1 or (ids[0].text or "").lower() != self._expected_udn.lower():
                raise DlnaError("Renderer identity mismatch")
        base = root.findtext(_DEVICE+"URLBase") or self._url
        _validate(base, host=self._host, loopback=True)
        try:
            control = urljoin(base, path)
        except ValueError:
            raise DlnaError("Invalid control endpoint") from None
        _validate(control, host=self._host, loopback=True)
        return service, control

    async def __aenter__(self):
        if self._client is not None:
            raise DlnaError("Control is already open")
        self._client = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=4), trust_env=False,
            cookie_jar=aiohttp.DummyCookieJar(), auto_decompress=False,
            headers={"Accept-Encoding": "identity"})
        try:
            self._service, self._control = await self._description()
            return self
        except BaseException:
            await self.__aexit__(None, None, None)
            raise

    async def __aexit__(self, *exc):
        client, self._client, self._ours = self._client, None, None
        await client.close()

    async def _xml(self, method, url, **kwargs):
        if self._client is None:
            raise DlnaError("Control is closed")
        try:
            async with self._client.request(method, url, allow_redirects=False, **kwargs) as response:
                if response.status != 200:
                    raise DlnaError(f"UPnP request failed (HTTP {response.status})")
                raw = bytearray()
                async for block in response.content.iter_chunked(8192):
                    if len(raw) + len(block) > _MAX_XML:
                        raise DlnaError("UPnP response too large")
                    raw.extend(block)
            return ET.fromstring(raw, parser=ET.XMLParser(target=_NoDTD()))
        except (aiohttp.ClientError, TimeoutError, ET.ParseError, ValueError, LookupError):
            raise DlnaError("UPnP request or XML response failed") from None

    async def _action(self, action, **params):
        envelope = ET.Element("s:Envelope", {
            "xmlns:s": _SOAP, "s:encodingStyle": "http://schemas.xmlsoap.org/soap/encoding/"})
        command = ET.SubElement(ET.SubElement(envelope, "s:Body"), "u:"+action, {"xmlns:u": self._service})
        ET.SubElement(command, "InstanceID").text = "0"
        for key, value in params.items():
            ET.SubElement(command, key).text = value
        root = await self._xml("POST", self._control, headers={
            "Content-Type": 'text/xml; charset="utf-8"',
            "SOAPAction": f'"{self._service}#{action}"'},
            data=ET.tostring(envelope, encoding="utf-8", xml_declaration=True, short_empty_elements=False))
        bodies = root.findall(f"{{{_SOAP}}}Body")
        if (root.tag != f"{{{_SOAP}}}Envelope" or len(bodies) != 1 or len(bodies[0]) != 1
                or bodies[0][0].tag != f"{{{self._service}}}{action}Response"):
            raise DlnaError("Unexpected AVTransport reply")
        return bodies[0][0]

    async def _state(self):
        info = await self._action("GetTransportInfo")
        if _field(info, "CurrentTransportStatus") != "OK":
            raise DlnaError("Transport status is not OK")
        return _field(info, "CurrentTransportState")

    async def start(self, stream_uri):
        """Start only from idle. Success confirms the command, not audible output."""
        _validate(stream_uri, media=True, loopback=self._host == LOOPBACK)
        async with self._lock:
            if ((self._expected_model or self._expected_udn)
                    and await self._description() != (self._service, self._control)):
                raise DlnaError("Renderer service changed")
            if await self._state() not in ("STOPPED", "NO_MEDIA_PRESENT"):
                raise DlnaBusy("Renderer is not idle")
            self._ours = None
            await self._action("SetAVTransportURI", CurrentURI=stream_uri, CurrentURIMetaData=_metadata(stream_uri))
            # Frontier Silicon may still be opening the supplied URI here.
            # Only wait for our own transition, never adopt other playback.
            async with asyncio.timeout(5):
                while (state := await self._state()) == "TRANSITIONING":
                    await asyncio.sleep(.075)
            if (state != "STOPPED"
                    or _field(await self._action("GetMediaInfo"), "CurrentURI") != stream_uri):
                raise DlnaBusy("Transport changed before playback")
            await self._action("Play", Speed="1")
            self._ours = stream_uri

    async def position(self) -> float | None:
        """Return the renderer's reported track time, independent of acoustic output."""
        async with self._lock:
            if not self._ours:
                return None
            try:
                info = await self._action("GetPositionInfo")
                if _field(info, "TrackURI") != self._ours:
                    return None
                stamp = _field(info, "RelTime").strip()
            except DlnaError:
                return None
            match = re.fullmatch(r"([0-9]{1,6}):([0-5][0-9]):([0-5][0-9](?:\.[0-9]{1,9})?)", stamp)
            if not match:
                return None
            hours, minutes, seconds = match.groups()
            return int(hours) * 3600 + int(minutes) * 60 + float(seconds)

    async def stop_if_ours(self):
        """Require both current track and media to match the unique session URI."""
        async with self._lock:
            uri, self._ours = self._ours, None
            if not uri or await self._state() not in ("PLAYING", "PAUSED_PLAYBACK"):
                return False
            if (_field(await self._action("GetPositionInfo"), "TrackURI") != uri
                    or _field(await self._action("GetMediaInfo"), "CurrentURI") != uri):
                return False
            await self._action("Stop")
            return True
