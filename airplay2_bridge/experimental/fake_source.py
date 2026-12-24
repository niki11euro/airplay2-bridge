"""Loopback-only test source for aiosendspin[server] 14.0.0."""

from directnetwork import LOOPBACK
import asyncio
from importlib import import_module

from aiohttp import web
from aiosendspin.noise import Identity, InMemoryServerPairingStore
from aiosendspin.server import AudioFormat, SendspinServer


_FORMAT = AudioFormat(sample_rate=48000, bit_depth=16, channels=2)
_BYTES_PER_SECOND = 48000 * 4
_BLOCK = _BYTES_PER_SECOND // 10


class Source:
    """Isolated test group with temporary identities and guest access."""

    async def __aenter__(self):
        self._server = SendspinServer(
            asyncio.get_running_loop(), Identity.generate(), "Loopback test",
            pairing_store=InMemoryServerPairingStore(),
        )
        # start_server() creates a Zeroconf instance even with discovery off.
        # Mount only the incoming WebSocket handler on a local ephemeral port.
        app = web.Application()
        app.router.add_get(self._server.API_PATH, self._server.on_client_connect)
        self._runner = web.AppRunner(app, access_log=None)
        try:
            await self._runner.setup()
            await web.TCPSite(self._runner, LOOPBACK, 0).start()
            port = self._runner.addresses[0][1]
            self.url = f"ws://{LOOPBACK}:{port}{self._server.API_PATH}"
        except BaseException:
            await self.__aexit__(None, None, None)
            raise
        return self

    async def __aexit__(self, *exc):
        try:
            await self._server.close()
        finally:
            await self._runner.cleanup()

    async def _players(self, count):
        async with asyncio.timeout(5):
            while len(self._server.connected_clients) < count:
                await asyncio.sleep(.01)
            members = list(self._server.connected_clients)
            for player in members:
                await self._server.approve_unpaired(player.client_id)
            active = []
            for player in members:
                while True:
                    roles = player.roles_by_family("player")
                    if (roles and player.available and not player.awaits_role_state("player")
                            and roles[0].get_audio_requirements()):
                        active.append((player,roles[0]))
                        break
                    await asyncio.sleep(.01)
            active.sort(key=lambda pair: pair[1].get_output_delay_us(),reverse=True)
            group=active[0][0].group
            for other,_ in active[1:]:
                await group.add_client(other)
            return active

    async def play(self, pcm_bytes: bytes, count=1) -> None:
        """Send a finite 48 kHz stereo S16LE clip, draining it before stream/end."""
        if not pcm_bytes or len(pcm_bytes) % 4:
            raise ValueError("Expected complete stereo S16LE frames")
        members=await self._players(count)
        player,role=members[0]
        # PyAV is lazy-loaded on the first commit. Keep a cold import outside
        # the explicit playback timeline so it cannot consume the player's lead.
        await asyncio.to_thread(import_module, "av")
        group = player.group
        stream = group.start_stream()
        try:
            async with asyncio.timeout(3):
                while any(p.awaits_playback(r) for p,r in members):
                    await asyncio.sleep(.01)
            lead = max(1_500_000, role.get_min_buffer_us(), role.get_required_lead_time_us())
            anchor = stream.now_us() + lead + role.get_output_delay_us() + 250_000
            for pos in range(0, len(pcm_bytes), _BLOCK):
                if not player.is_connected:
                    raise ConnectionError("Test player disconnected")
                await stream.sleep_to_limit_buffer(lead + 1_000_000)
                chunk = pcm_bytes[pos:pos + _BLOCK]
                stream.prepare_audio(chunk, _FORMAT)
                # Use source sample positions, independent of event-loop jitter.
                await stream.commit_audio(play_start_us=anchor + pos * 1_000_000 // _BYTES_PER_SECOND)
            await stream.flush_audio()
            end = anchor + len(pcm_bytes) * 1_000_000 // _BYTES_PER_SECOND
            await asyncio.sleep(max(0, end - stream.now_us()) / 1_000_000 + .1)
        finally:
            await group.stop()
        await asyncio.sleep(.05)  # let the peer process stream/end
