"""Exercise HA state deltas and AirPlay controls without a network or audio devices."""
import asyncio
import json
import unittest
from unittest.mock import AsyncMock, Mock, patch

import bridge
from controls import Home


class ControlsTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.home = Home("fixture")
        self.messages = []
        self.home.ws = Mock(send=AsyncMock(side_effect=self.acknowledge))
        self.clock = self.enterContext(patch.object(bridge, "time"))
        self.clock.monotonic.return_value = 100.0
        with patch.object(bridge, "Output", side_effect=lambda *args: Mock(drops=0, last=None)):
            self.echo = self.room("echo", "Testlautsprecher", 100)
            self.radio = self.room("radio", "DigitRadio", -850)
        self.home.change({"a": {
            self.echo.entity: {"s": "idle", "a": {"volume_level": .32}},
            self.radio.entity: {"s": "idle", "a": {"volume_level": .67}},
        }})
        await self.tick()

    def room(self, key, name, offset):
        cfg = {"name": name, "entity": f"media_player.{key}",
               "provider": f"vban_receiver--{key}", "latency_ms": offset}
        room = bridge.Room(key, cfg, self.home, Mock())
        room.rx.command = Mock(return_value=True)
        self.home.rooms[room.entity] = room
        room.task = asyncio.create_task(room.control())
        self.addAsyncCleanup(self.cancel, room.task)
        return room

    async def cancel(self, task):
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    def acknowledge(self, raw):
        msg = json.loads(raw)
        self.assertEqual((msg["type"], msg["domain"]), ("call_service", "media_player"))
        self.messages.append((msg["service"], msg["service_data"]))
        self.home.pending[msg["id"]].set_result(True)

    async def tick(self):
        # Mocked service acknowledgments are immediate. Run each waiting controller once.
        await asyncio.sleep(0)
        for room in self.home.rooms.values():
            if room.task.done():
                room.task.result()
        self.assertFalse(self.home.pending)

    def change(self, room, state, **attrs):
        self.home.change({"c": {room.entity: {"+": {"s": state, "a": attrs}}}})

    async def start(self, room):
        room.rx.active = True
        room.event("start", None)
        await self.tick()
        self.change(room, "playing", media_content_id=room.uri)
        await self.tick()

    async def test_live_offset_preserves_transport_and_ordinary_timing(self):
        r = self.radio
        r.rx.offset_ms = -550  # all 320 ms of listening history fit at this offset
        flags = dict(buffer_correction=True,buffer_diagnostics=False,adaptive_timing=False)
        r.configure(flags)
        await self.start(r)
        self.messages.clear()
        self.assertEqual(r.rx.listen_reserve, 320)
        stream = b"".join(i.to_bytes(8, "little")*48 for i in range(1600))
        r.pcm(stream[:319*384])
        r.output.send.assert_not_called()
        r.output.last = 100.
        self.assertFalse(r.can_measure())
        r.pcm(stream[319*384:1000*384])
        r.output.send.assert_called_once_with(stream[:680*384])
        self.assertTrue(r.can_measure())
        for i, delta in enumerate((-10, -20, 10, 500, -320, 0)):
            r.set_listen(delta,owner="e"*32 if delta else None)
            r.configure(flags)  # unrelated config refresh
            start = 1000 + i*20
            r.pcm(stream[start*384:(start+20)*384])
            out = r.output.send.call_args.args[0]
            self.assertEqual(len(out),20*384)
            first = start - 320 - delta
            self.assertEqual(out[4*384:],stream[(first+4)*384:(first+20)*384])
            self.assertEqual(r.snapshot()['listen_ms'],delta)
            self.assertEqual(self.echo.snapshot()['listen_ms'],0)
        self.assertEqual(r.output.send.call_count,7)
        self.assertFalse(r.snapshot()['listening'])
        self.assertEqual(r.session,1)
        self.assertEqual(r.generation,0)
        self.assertEqual(r.rx.offset_ms,-550)
        self.assertEqual(self.messages,[])

    async def test_live_history_cleared_across_pause_and_gap(self):
        r = self.radio
        r.rx.offset_ms = -550
        r.configure(dict(buffer_correction=False,buffer_diagnostics=False,adaptive_timing=False))
        await self.start(r)
        r.pcm(b'x' * 900 * 384)
        r.set_listen(-40,owner="a"*32)
        r.event("pause",None)
        r.event("resume",None)
        self.assertFalse(r.snapshot()['listening'])
        r.output.send.reset_mock()
        r.pcm(b'y' * 320 * 384)
        r.output.send.assert_not_called()
        r.pcm(b'y' * 30 * 384)
        r.output.send.assert_called_once_with(b'y' * 30 * 384)
        r.set_listen(10,owner="a"*32)
        self.clock.monotonic.return_value += 1.01
        r.pcm(b'z' * 330 * 384)
        self.assertFalse(r.snapshot()['listening'])
        self.assertEqual(r.output.send.call_args.args[0], b'z' * 10 * 384)

    async def test_short_stalls_do_not_clear_the_tap_or_drop_the_history(self):
        r = self.radio
        r.rx.offset_ms = -550
        r.configure(dict(buffer_correction=True,buffer_diagnostics=False,adaptive_timing=True))
        await self.start(r)
        r.deliver(b'a'*900*384)
        r.set_listen(150,owner="c"*32)
        r.deliver(b'b'*8*384)
        for stall in (.1461,.125,.4):
            self.clock.monotonic.return_value += stall
            r.output.send.reset_mock()
            r.deliver(b'c'*8*384)
            r.output.send.assert_called_once_with(b'a'*8*384)
            self.assertEqual(r.snapshot()["listen_ms"],150)
            self.assertEqual(r._prime,0)
        r.flush()
        self.assertIsNone(r.listen_owner)
        self.assertEqual(r._prime,320*384)

    async def test_live_reserve_limits_and_lease(self):
        r = self.radio
        for base, advance, reserve in ((-1900,0,0),(-1890,0,0),(-1500,0,0),(-900,0,0),
                                       (-890,10,0),(-880,16,0),(-850,16,30),(-800,16,80),
                                       (-560,16,320),(0,16,320),(1995,16,320)):
            r.rx.offset_ms = base
            r.configure(dict(buffer_correction=True,buffer_diagnostics=False,adaptive_timing=True))
            self.assertEqual((r.rx.advance_ms,r.rx.listen_reserve),(advance,reserve))
            self.assertGreaterEqual(base-advance-reserve,-1900)
            self.assertEqual(r.snapshot()['requested_ms'],base-advance-reserve)
            with self.assertRaises(ValueError):
                r.set_listen(-reserve-10,owner="d"*32)
            if base > 1990:
                with self.assertRaises(ValueError):
                    r.set_listen(10,owner="d"*32)
        await self.start(r)
        r.deliver(b'x' * 900 * 384)
        r.set_listen(-20,owner="d"*32)
        for i in range(201):
            self.clock.monotonic.return_value = 100. + .1*i
            r.deliver(bytes(8*48))
        self.assertIsNone(r.listen_owner)
        self.assertEqual(r.listen_ms,0)

    def test_realtime_reserve_never_pushes_a_user_setting_past_the_soft_limit(self):
        for offset in range(-1900,2001):
            for adaptive in (False,True):
                advance, reserve = bridge.timing_reserves(offset, adaptive)
                self.assertIn(advance,range(17))
                self.assertIn(reserve,range(0,321,10))
                if not adaptive:
                    self.assertEqual(advance,0)
                requested = offset - advance - reserve
                self.assertGreaterEqual(requested,min(-900,offset))
                self.assertEqual(requested + advance + reserve,offset)
        self.assertEqual(bridge.timing_reserves(-550,True),(16,320))
        self.assertEqual(bridge.timing_reserves(-750,True),(16,130))

    async def test_shortened_reserve_is_repaid_once_and_still_adjustable(self):
        r = self.radio
        r.configure(dict(buffer_correction=False,buffer_diagnostics=False,adaptive_timing=False))
        await self.start(r)
        self.assertEqual((r.rx.offset_ms,r.rx.listen_reserve),(-850,50))
        signal = b"".join(i.to_bytes(8, "little")*48 for i in range(110))
        r.pcm(signal[:90*384])
        r.output.send.assert_called_once_with(signal[:40*384])
        r.set_listen(-50,owner="e"*32)
        r.pcm(signal[90*384:])
        self.assertEqual(r.output.send.call_args.args[0][4*384:],signal[94*384:])

    async def test_measurement_with_missing_dlna_status_is_bounded(self):
        r = self.radio
        await self.start(r)
        r.output.last = 99.99
        r.pcm(bytes(1024))
        self.assertTrue(r.can_measure())
        self.change(r, "unavailable", media_content_id="")
        self.assertFalse(r.rx.playing)
        self.assertTrue(r.snapshot()["measurable"])
        self.clock.monotonic.return_value += 1
        self.assertFalse(r.can_measure())
        r.output.last = 100.99
        self.assertTrue(r.can_measure())
        self.clock.monotonic.return_value = 176.
        r.output.last = 175.99
        self.assertFalse(r.can_measure())
        self.assertEqual(len(self.messages), 1)

    async def test_stream_type_before_and_after_start_is_session_local(self):
        room = self.radio
        def metadata(code, value=""):
            room.rx._item(b"ssnc", code, value)
        with self.assertLogs("bridge",level="INFO") as logs:
            metadata(b"styp","Buffered")
            self.assertIsNone(room.snapshot()["stream_type"])
            metadata(b"abeg")
            self.assertEqual(room.snapshot()["stream_type"],"Buffered")
            metadata(b"pfls")
            metadata(b"pres")
            self.assertEqual(room.snapshot()["stream_type"],"Buffered")
            metadata(b"aend")
            self.assertIsNone(room.snapshot()["stream_type"])
            metadata(b"abeg")
            self.assertIsNone(room.snapshot()["stream_type"])
            metadata(b"styp","Realtime")
            self.assertEqual(room.snapshot()["stream_type"],"Realtime")
            self.assertIsNone(self.echo.snapshot()["stream_type"])
            metadata(b"aend")
            metadata(b"styp","Classic")
            metadata(b"abeg")
            self.assertEqual(room.snapshot()["stream_type"],"Classic")
            metadata(b"aend")
        self.assertEqual([r.getMessage() for r in logs.records if "stream_type=" in r.getMessage()],[
            "AirPlay radio session pending stream_type=Buffered",
            "AirPlay radio session 1 stream_type=Buffered",
            "AirPlay radio session 2 stream_type=Realtime",
            "AirPlay radio session pending stream_type=Classic",
            "AirPlay radio session 3 stream_type=Classic"])
        self.assertFalse(self.messages)

    async def test_stream_type_rejects_unknown_values_and_clears_abandoned_start(self):
        room = self.echo
        room.event("stream_type","Classic")
        room.event("withdraw",None)
        room.event("start",None)
        self.assertIsNone(room.snapshot()["stream_type"])
        with self.assertNoLogs("bridge",level="INFO"):
            for value in ("Realtime\nprivate","private","",None,["Classic"]):
                room.event("stream_type",value)
        self.assertIsNone(room.snapshot()["stream_type"])

    async def test_max_input_gap_is_in_milliseconds_and_resets_only_at_new_session(self):
        room = self.echo
        await self.start(room)
        room.rx.guard.max_gap = .123456
        self.assertEqual(room.snapshot()["max_input_gap_ms"],123.5)
        room.flush()
        self.assertEqual(room.snapshot()["max_input_gap_ms"],123.5)
        self.assertEqual(self.radio.snapshot()["max_input_gap_ms"],0.)
        room.event("stop",None)
        self.assertEqual(room.snapshot()["max_input_gap_ms"],123.5)
        room.event("start",None)
        self.assertEqual(room.snapshot()["max_input_gap_ms"],0.)

    async def test_confirmed_player_still_needs_recent_audio_and_no_pending_flush(self):
        room = self.echo
        await self.start(room)
        room.pcm(bytes(1024))
        self.assertTrue(room.rx.playing)
        for stale in (None, 99.75, 100.1):
            room.output.last = stale
            self.assertFalse(room.can_measure())
        room.output.last = 99.99
        self.assertTrue(room.can_measure())
        room.rx._item(b"ssnc", b"pfls", "")
        self.assertFalse(room.receiving)
        self.assertFalse(room.can_measure())
        room.pcm(bytes(1024))
        self.assertTrue(room.receiving)
        self.assertFalse(room.rx.streaming)
        self.assertFalse(room.can_measure())
        room.rx._item(b"ssnc", b"prsm", "")
        self.assertTrue(room.rx.streaming)
        self.assertTrue(room.can_measure())

    async def test_probe_exact_delay_varied_chunks_and_room_isolation(self):
        room = self.echo
        await self.start(room)
        await self.start(self.radio)
        self.messages.clear()
        for delay in (220, 240, 260, 450, 480, 420):
            room.output.send.reset_mock()
            room.set_probe(delay)
            self.assertEqual(room.snapshot()["probe_ms"], delay)
            self.assertFalse(room.snapshot()["muted"])
            self.assertEqual(self.radio.snapshot()["probe_ms"], 0)
            chunks = [bytes([n + 1]) * size for n, size in enumerate(
                (8, 1024, 3072, 384 * delay - 2048, 8192, 110000))]
            for block in chunks:
                room.deliver(block)
            sent = [call.args[0] for call in room.output.send.call_args_list]
            self.assertEqual([len(x) for x in sent], [len(x) for x in chunks])
            raw = b"".join(chunks)
            self.assertEqual(b"".join(sent), (bytes(384 * delay) + raw)[:len(raw)])
            self.assertEqual(room.snapshot()["probe_ms"], delay)
        self.radio.deliver(b"ordinary")
        self.radio.output.send.assert_called_once_with(b"ordinary")
        room.set_probe(0)
        room.deliver(b"original")
        room.output.send.assert_called_with(b"original")
        self.assertEqual(self.messages, [])

    async def test_probe_mute_precedence_and_no_leak_after_mute(self):
        room = self.radio
        await self.start(room)
        size = 220 * 384
        room.set_probe(220)
        room.deliver(b"a" * size)
        room.mute_until = 101.
        room.deliver(b"b" * size)
        room.output.send.assert_called_with(bytes(size))
        self.clock.monotonic.return_value = 102.
        room.deliver(b"c" * size)
        room.output.send.assert_called_with(bytes(size))
        room.deliver(b"d" * size)
        room.output.send.assert_called_with(b"c" * size)
        room.set_probe(0)
        self.assertEqual(room.mute_until, 101.)

    async def test_probe_deadline_silent_cleanup_and_invalid_input(self):
        room = self.radio
        await self.start(room)
        for invalid in (-1, 1, 219, 241, 400, 481, True, 240., 450., "220"):
            with self.assertRaises(ValueError):
                room.set_probe(invalid)
        room.set_probe(220)
        first_timer = room._probe_timer
        room.set_probe(240)
        self.assertTrue(first_timer.cancelled())
        self.clock.monotonic.return_value = 109.99
        self.assertEqual(room.snapshot()["probe_ms"], 240)
        self.clock.monotonic.return_value = 110.
        self.assertEqual(room.snapshot()["probe_ms"], 0)
        self.assertFalse(room._probe)
        room.set_probe(260)
        self.clock.monotonic.return_value = 120.
        room.deliver(b"immediate")
        room.output.send.assert_called_with(b"immediate")
        self.assertEqual(room.snapshot()["probe_ms"], 0)
        with patch.object(asyncio.get_running_loop(), "call_later") as schedule:
            room.set_probe(240)
            seconds, callback, arg = schedule.call_args.args
            self.assertEqual(seconds, 10.)
            callback(arg)
            self.assertEqual(room.snapshot()["probe_ms"], 0)
            self.assertFalse(room._probe)

    async def test_probe_cleared_on_session_and_output_boundaries(self):
        room = self.echo
        await self.start(room)
        for event in ("pause", "resume", "stop"):
            before = room.snapshot()["generation"]
            room.set_probe(220)
            room.event(event, None)
            self.assertEqual(room.snapshot()["generation"], before + 1)
            self.assertEqual(room.snapshot()["probe_ms"], 0)
        room.set_probe(240)
        room.event("start", None)
        self.assertEqual(room.snapshot()["probe_ms"], 0)
        room.set_probe(220)
        self.change(room, "paused", media_content_id=room.uri)
        self.assertEqual(room.snapshot()["probe_ms"], 0)
        self.change(room, "playing", media_content_id=room.uri)
        room.set_probe(220)
        self.change(room, "playing", media_content_id="spotify:track:song")
        self.assertEqual(room.snapshot()["probe_ms"], 0)
        self.assertTrue(room.yielded)
        room.set_probe(240)
        await room.stop()
        self.assertEqual(room.snapshot()["probe_ms"], 0)
        self.assertIsNone(room._probe_timer)

    async def test_no_unconfirmed_or_stale_session_for_digital_mute(self):
        r = self.radio
        await self.start(r)
        r.output.last = 99.99
        r.pcm(bytes(1024))
        self.change(r, "unavailable", media_content_id="")
        self.assertTrue(r.can_measure())
        self.change(r, "idle")
        self.change(r, "unavailable")
        self.assertFalse(r.can_measure())
        self.change(r, "playing", media_content_id=r.uri)
        self.change(r, "unavailable")
        self.assertTrue(r.can_measure())
        r.event("stop",None)
        r.event("start",None)
        r.pcm(bytes(1024))
        self.assertFalse(r.can_measure())

    async def test_entity_add_update_remove_and_return(self):
        room = self.echo
        self.change(room, "playing", source="VBAN Receiver [EchoAirPlay]", volume_level=.4)
        self.assertTrue(room.ours)
        self.assertEqual((room.rx.volume, self.radio.rx.volume), (40, 67))
        self.home.change({"c": {room.entity: {"-": {"a": ["source"]}}}})
        self.assertFalse(room.ours)
        self.assertEqual(self.home.states[room.entity]["a"], {"volume_level": .4})
        self.home.change({"r": [room.entity]})
        self.assertEqual(room.state, "unavailable")
        room.event("start", None)
        await self.tick()
        self.assertFalse(self.messages)
        self.home.change({"a": {room.entity: {"s": "idle", "a": {}}}})
        await self.tick()
        self.assertEqual([service for service, _ in self.messages], ["play_media"])

    async def test_two_independent_players_and_offsets(self):
        await self.start(self.echo)
        self.echo.event("start", None)
        await self.start(self.radio)
        self.assertEqual((self.echo.rx.offset_ms, self.radio.rx.offset_ms), (100, -850))
        self.assertEqual(self.messages, [
            ("play_media", {"entity_id": f"media_player.{key}", "media_content_type": "music",
                            "media_content_id": f"vban_receiver--{key}://audio_source/main"})
            for key in ("echo", "radio")
        ])
        self.echo.event("stop", None)
        await self.tick()
        self.assertEqual(self.messages[2:], [("media_stop", {"entity_id": self.echo.entity})])
        self.echo.pcm(b"ignored")
        self.radio.pcm(b"music")
        self.echo.output.send.assert_not_called()
        self.radio.output.send.assert_called_once_with(b"music")

    async def test_yield_to_spotify_until_new_airplay_session(self):
        room = self.radio
        await self.start(room)
        self.messages.clear()
        room.event("volume", 67)
        self.clock.monotonic.return_value += 3
        room.event("volume", 75)
        self.change(room, "playing", source="Spotify", media_content_id="spotify://track/test")
        await self.tick()
        self.assertTrue(room.yielded)
        room.pcm(b"ignored")
        room.output.send.assert_not_called()
        room.event("volume", 80)
        room.event("stop", None)
        await self.tick()
        self.assertFalse(self.messages)
        await self.start(room)
        self.assertFalse(room.yielded)
        self.assertEqual([service for service, _ in self.messages], ["play_media"])

    async def test_no_stop_without_own_source(self):
        self.change(self.echo, "playing", source="Spotify", media_content_id="spotify:track:abc")
        self.echo.event("start", None)
        await self.tick()
        self.echo.event("stop", None)
        await self.tick()
        self.assertEqual([service for service, _ in self.messages], ["play_media"])

    async def test_manual_vban_selection_after_airplay_ended(self):
        room = self.echo
        await self.start(room)
        self.messages.clear()
        room.event("stop", None)
        await self.tick()
        self.change(room, "idle", media_content_id="")
        await self.tick()
        self.change(room, "playing", media_content_id=room.uri)
        await self.tick()
        self.assertEqual(self.messages, [("media_stop", {"entity_id": room.entity})])

    async def test_spotify_uri_overrides_stale_vban_label(self):
        room = self.echo
        await self.start(room)
        self.messages.clear()
        self.change(room, "playing", source=room.stream)
        # HA updates the track URI before the source name.
        self.change(room, "playing", media_content_id="spotify:track:abc")
        self.assertFalse(room.ours)
        room.event("stop", None)
        await self.tick()
        self.assertFalse(self.messages)

    async def test_bidirectional_volume_no_initial_jump_or_feedback(self):
        room = self.echo
        await self.start(room)
        self.messages.clear()
        room.event("volume", 95)  # sender default
        self.clock.monotonic.return_value += 1
        room.event("volume", 33)  # rounded reflection of the current level
        await self.tick()
        self.assertFalse(self.messages)
        self.change(room, "playing", volume_level=.48)
        room.rx.command.assert_called_with("volume", 48)
        room.rx.command.reset_mock()
        self.clock.monotonic.return_value += 3
        room.event("volume", 42)
        room.event("volume", 0)
        await self.tick()
        self.assertEqual(self.messages, [
            ("volume_set", {"entity_id": room.entity, "volume_level": 0.0})
        ])
        self.change(room, "playing", volume_level=0)
        room.rx.command.assert_not_called()
        self.radio.rx.command.assert_not_called()

    async def test_reject_foreign_player_and_unrelated_services(self):
        with self.assertRaises(ValueError):
            await self.home.call("media_player.unrelated", "media_stop")
        with self.assertRaises(ValueError):
            await self.home.call(self.echo.entity, "turn_off")
        self.assertFalse(self.messages)

    async def test_correction_requires_own_confirmed_playback(self):
        room = self.echo
        room.rx.active = True
        room.event("start", None)
        self.assertFalse(room.rx.playing)
        self.change(room, "buffering", media_content_id=room.uri)
        self.assertFalse(room.rx.playing)
        self.change(room, "playing", media_content_id=room.uri)
        self.assertTrue(room.rx.playing)
        self.assertFalse(self.radio.rx.playing)
        for not_playing in ("paused", "unavailable", "buffering"):
            room.rx.guard.started = 75.
            self.change(room, not_playing)
            self.assertFalse(room.rx.playing)
            self.assertIsNone(room.rx.guard.started)
            self.change(room, "playing", media_content_id=room.uri)
            self.assertTrue(room.rx.playing)
        self.change(room, "playing", source="Spotify", media_content_id="spotify:track:x")
        self.assertFalse(room.rx.playing)
        room.event("stop", None)
        self.assertFalse(room.rx.playing)

    async def test_no_trim_after_send_error_flush_and_resume(self):
        room = self.radio
        await self.start(room)
        guard = room.rx.guard
        guard.started = 75.
        room.output.send.side_effect = lambda _: setattr(room.output, "drops", 1)
        room.pcm(bytes(1024))
        self.assertIsNone(guard.started)
        guard.started = 80.
        room.rx._item(b"ssnc", b"pfls", "")
        room.output.boundary.assert_called_once()  # immediate flush before delayed pause
        self.assertIsNone(guard.started)
        room.rx._item(b"ssnc", b"pres", "")
        self.assertIsNone(room.rx._pause)
        room.event("pause", None)
        room.event("resume", None)
        self.assertEqual(room.output.boundary.call_count, 3)
        room.event("stop", None)
        self.assertFalse(room.rx.playing)

    async def test_handoff_is_telemetry_only_in_either_order(self):
        for room, signed in ((self.echo, "+250"), (self.radio, "-250")):
            room.event("start", None)
            self.assertIn("missing", room.handoff())
            room.output.last = 99.75 if room == self.echo else 100.25
            if room == self.echo:
                room.pcm(bytes(1024))
            self.change(room, "playing", media_content_id=room.uri)
            if room == self.radio:
                room.pcm(bytes(1024))
            self.assertIn(signed, room.handoff())
            self.assertEqual(room.rx.guard.trims, 0)
            room.event("stop", None)
            room.event("start", None)
            self.assertIsNone(room.first_packet_at)
