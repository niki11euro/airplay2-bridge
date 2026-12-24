"""Pair and dial the configured local Echo as an authenticated Sendspin player."""
import asyncio
import re

from aiohttp import ClientSession, TraceConfig
from aiosendspin.models.types import PairMethod
from aiosendspin.noise import decode_psk_token
from aiosendspin.noise.pairing import PairingAttempt

from experimental.dlna_control import _validate


class PairRequired(RuntimeError):
    """No authenticated pairing could be established for the configured Echo."""


_PAIR_ERROR = "Der Sendspin-Player konnte nicht gekoppelt werden. Bitte den Sendspin-Kopplungstoken prüfen."
_TIMEOUT = 10
_HA_URL = "ws://supervisor/core/websocket"


async def _home_token(home, client_id):
    # Separate from Home.run's subscriptions. Never authenticate a redirect.
    async def reject_redirect(*args):
        raise PairRequired(_PAIR_ERROR)

    trace = TraceConfig()
    trace.on_request_redirect.append(reject_redirect)
    async with (asyncio.timeout(5), ClientSession(trust_env=False, trace_configs=[trace]) as session,
                session.ws_connect(_HA_URL, max_msg_size=8192) as ws):
        if (await ws.receive_json()).get("type") != "auth_required":
            raise PairRequired(_PAIR_ERROR)
        await ws.send_json(dict(type="auth", access_token=home.token))
        if (await ws.receive_json()).get("type") != "auth_ok":
            raise PairRequired(_PAIR_ERROR)
        await ws.send_json(dict(id=1, type="sendspin/get_pairing_token", client_id=client_id))
        msg = await ws.receive_json()
        if msg.get("type") != "result" or msg.get("id") != 1 or msg.get("success") is not True:
            raise PairRequired(_PAIR_ERROR)
        return msg["result"]["token"]


async def _attempt(home, client_id, token):
    try:
        if token is None:
            token = await _home_token(home, client_id)
        if not isinstance(token, str) or not 1 <= len(token) <= 512:
            raise ValueError
        decoded = decode_psk_token(token)
        if decoded.client_id != client_id:
            raise ValueError
        return PairingAttempt(PairMethod.PAIRING_PSK, client_id=client_id,
                              pairing_psk=decoded.pairing_psk)
    except Exception:
        # Never include HA's response, credentials or decoder exceptions.
        raise PairRequired(_PAIR_ERROR) from None


async def connect_echo(server, url, client_id, home, token=None, *, automatic=False):
    """Return only the expected paired, available player. No guest approval."""
    if not isinstance(client_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", client_id):
        raise ValueError("Ungültige Sendspin-Gerätekennung.")
    if not isinstance(url, str) or not re.fullmatch(r"ws://[0-9.]+:[1-9][0-9]{0,4}/sendspin", url):
        raise ValueError("Ungültige lokale Sendspin-Adresse.")
    _validate("http://" + url[5:], loopback=True)
    if server.get_client_id_for_url(url) not in (None, client_id):
        raise PairRequired(_PAIR_ERROR)
    store = server.pairing_store
    if await store.unpaired_approval(client_id) is not None:
        raise PairRequired(_PAIR_ERROR)
    attempt = None
    if token is not None or await store.record_by_client_id(client_id) is None:
        if automatic:
            raise PairRequired(_PAIR_ERROR)
        attempt = await _attempt(home, client_id, token)
    # Pin the handshake to the configured client even on a stored-credential
    # dial. A WebSocket connection alone says nothing about authentication.
    server.register_client_url(client_id, url)
    try:
        async with asyncio.timeout(_TIMEOUT):
            await server.connect_to_client_and_wait(url, for_playback=not automatic, pairing_attempt=attempt)
            while True:
                client = server.get_client(client_id)
                if client is not None and client.is_connected and client.available:
                    if client.client_id != client_id or not client.is_paired:
                        raise PairRequired(_PAIR_ERROR)
                    if client.roles_by_family("player") and not client.awaits_role_state("player"):
                        return client
                await asyncio.sleep(.02)
    except BaseException as exc:
        # The SDK dial task outlives the waiter. Do not retry a rejected token
        # or retain an unauthorized connection after cancellation or timeout.
        server.disconnect_from_client(url)
        if automatic and isinstance(exc, Exception) and not isinstance(exc, PairRequired):
            raise ConnectionError("Echo nicht frei oder unerreichbar.") from None
        if isinstance(exc, Exception):
            raise PairRequired(_PAIR_ERROR) from None
        raise
