"""Integration boundaries with local fixtures only. No HA requests or real players."""
from directnetwork import LOOPBACK
import asyncio
import json
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from aiohttp import ClientSession
from aiohttp.test_utils import TestClient,TestServer,make_mocked_request

from bridge import Runtime, Room
from controls import Home
from livestream import LiveServer, LocalOutput, HEADER
from panel import Store, Panel, Problem
from timeline import RESERVE_MS
from directnetwork import PRIVATE_LANS, SupervisorNetwork

NETWORK = SupervisorNetwork(str(PRIVATE_LANS[0][1]), str(PRIVATE_LANS[0][2]))


def options():
    return dict(echo=dict(name="Testlautsprecher",entity="media_player.a",
        provider="vban_receiver--a",latency_ms=100),
        radio=dict(name="DigitRadio",entity="media_player.b",
        provider="vban_receiver--b",latency_ms=-850))


class Listening(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.file = Path(tmp.name)/"bridge.json"
        self.store = Store(options(), self.file)
        self.room = room = SimpleNamespace(
            instance="a"*32, session=7, listen_reserve=200, listen_owner=None,
            measurement_owner=None, closing=False, wanted=True,
            rx=SimpleNamespace(active=True), state="playing", can_measure=Mock(return_value=True),
            snapshot=Mock(return_value={"muted":False, "probe_ms":0, "measurable":True}))
        def listen(delta, owner=None):
            room.listen_owner = owner
            room.delta = delta
        room.set_listen = Mock(side_effect=listen)
        self.runtime = SimpleNamespace(rooms={"radio":room}, lock=asyncio.Lock(),
                                      commit=AsyncMock(side_effect=lambda st,d,f:st.save(d,f)))
        self.panel = Panel(self.runtime,self.store)
        self.panel.network = NETWORK
        scope = dict(id="radio", instance=room.instance, session=room.session, revision=0)
        self.request = dict(scope, owner="b"*32, delta_ms=-10, release=False)
        self.update = dict(scope, audition=True, entity="media_player.b", previous_ms=-850, latency_ms=-860)
        self.release = dict(self.request, release=True, delta_ms=0)

    def stop(self):
        self.room.wanted = self.room.rx.active = False
        self.room.state = "idle"
        self.room.can_measure.return_value = False

    async def test_listen_preview_is_absolute_idempotent_and_never_saved(self):
        headers = {"X-Bridge":"1"}
        with patch("aiohttp.web_request.BaseRequest.remote",NETWORK.peer):
            async with TestClient(TestServer(self.panel.app())) as client:
                for delta in (-10,-10,-200,500,0):
                    response = await client.post("/api/listen",headers=headers,
                                                 json=dict(self.request,delta_ms=delta))
                    self.assertEqual(await response.json(),dict(ok=True,delta_ms=delta))
                    self.assertEqual(self.room.delta,delta)
                    self.room.set_listen.assert_called_with(delta,owner=self.request["owner"])
        self.stop()
        self.store.revision += 1
        async with self.panel.lock:
            for _ in range(2):
                result = await self.panel.command("listen",self.release)
                self.assertEqual(result,dict(ok=True,delta_ms=0))
                self.room.set_listen.assert_called_with(0)
        self.assertIsNone(self.room.listen_owner)
        self.runtime.commit.assert_not_awaited()
        self.assertFalse(self.file.exists())
        self.assertEqual(self.store.devices, options())

    async def test_invalid_receiver_timing_blocks_calibration_but_allows_release(self):
        for flag in ("latency_reset", "latency_ignored"):
            self.room.snapshot.return_value[flag] = True
            with self.assertRaisesRegex(Problem, "Zeitversatz"):
                await self.panel.command("listen", self.request)
            with self.assertRaisesRegex(Problem, "Zeitversatz"):
                await self.panel.command("mute", dict(self.request, muted=True, probe_ms=0))
            await self.panel.command("listen", self.release)
            self.room.snapshot.return_value[flag] = False
        await self.panel.command("listen", self.request)
        await self.panel.command("listen", self.release)
        self.stop()
        self.room.rx.latency_reset = True
        with self.assertRaisesRegex(Problem, "Zeitversatz"):
            await self.panel.command("update", self.update)
        self.runtime.commit.assert_not_awaited()

    async def test_listen_requires_exact_schema_live_instance_and_delay_limits(self):
        data = self.request
        invalid = [{k:v for k,v in data.items() if k != field} for field in data]
        invalid += [dict(data,delta_ms=x) for x in (-210,510,9,10.,True,"10",None)]
        invalid += [dict(data,owner=x) for x in ("a"*31,"A"*32,"x"*32,None,False)]
        invalid += [dict(data,**changes) for changes in (
            {"release":0},{"release":True},{"revision":False},{"session":7.0},
            {"revision":1},{"session":6},{"instance":"old"},{"id":"echo"},{"extra":"private"})]
        invalid += [dict(self.release,**changes) for changes in (
            {"session":6},{"instance":"old"},{"delta_ms":False},{"delta_ms":0.0})]
        for item in invalid:
            with self.assertRaises(Problem):
                await self.panel.command("listen",item)
        for base,delta in ((-1900,-10),(1995,10)):
            self.store.devices["radio"]["latency_ms"] = base
            with self.assertRaises(Problem):
                await self.panel.command("listen",dict(data,delta_ms=delta))
        self.room.set_listen.assert_not_called()
        self.assertFalse(self.file.exists())

    async def test_listen_and_measurement_are_exclusive_and_expired_owner_is_rechecked(self):
        room = self.room
        for lock in (self.panel.lock,self.runtime.lock):
            async with lock:
                with self.assertRaises(Problem):
                    await self.panel.command("listen",self.request)
        room.can_measure.return_value = False
        with self.assertRaises(Problem):
            await self.panel.command("listen",self.request)
        room.can_measure.return_value = True
        for muted,probe,owner in ((True,0,None),(False,480,None),(False,0,self.request["owner"])):
            room.snapshot.return_value.update(muted=muted, probe_ms=probe)
            room.measurement_owner = owner
            with self.assertRaises(Problem):
                await self.panel.command("listen",self.request)
        room.measurement_owner = None
        room.listen_owner = "d"*32
        for data in (self.request,self.release):
            with self.assertRaises(Problem):
                await self.panel.command("listen",data)
        room.set_listen.assert_not_called()
        room.snapshot.side_effect = lambda: setattr(room,"listen_owner",None) or room.snapshot.return_value
        await self.panel.command("listen",self.request)
        room.snapshot.side_effect = None
        with self.assertRaisesRegex(Problem,"Hörvergleich"):
            await self.panel.command("mute",dict(self.request,muted=True,probe_ms=0))
        self.assertEqual(room.listen_owner,self.request["owner"])

    async def test_only_last_audition_can_be_confirmed_once_idle_in_same_session(self):
        await self.panel.command("listen",dict(self.request,delta_ms=500))
        await self.panel.command("listen",self.request)
        await self.panel.command("listen",self.release)
        with self.assertRaises(Problem):
            await self.panel.command("update",self.update)
        self.stop()
        for state in ("playing","buffering"):
            self.room.state = state
            with self.assertRaises(Problem):
                await self.panel.command("update",self.update)
        self.room.state = "idle"
        invalid = [{k:v for k,v in self.update.items() if k != field}
                   for field in self.update if field != "audition"]
        invalid += [dict(self.update,**changes) for changes in (
            {"audition":1},{"calibration":True},{"calibration":False},{"name":"New"},
            {"session":6},{"instance":"old"},{"entity":"media_player.a"},{"revision":1},
            {"previous_ms":-840},{"latency_ms":-350},{"latency_ms":-855},{"latency_ms":-860.0})]
        for item in invalid:
            with self.assertRaises(Problem):
                await self.panel.command("update",item)
        self.room.session += 1
        with self.assertRaises(Problem):
            await self.panel.command("update",dict(self.update,session=self.room.session))
        self.room.session -= 1
        self.runtime.commit.assert_not_awaited()
        self.assertFalse(self.file.exists())
        await self.panel.command("update",self.update)
        saved = Store(options(),self.file)
        self.assertEqual(saved.devices["radio"]["latency_ms"],-860)
        self.assertEqual(saved.devices["echo"]["latency_ms"],100)
        self.assertNotIn(self.request["owner"],self.file.read_text())
        with self.assertRaises(Problem):
            await self.panel.command("update",self.update)

    async def test_reset_discards_previous_audition_and_release_does_not_extend_confirmation(self):
        with patch("panel.time") as clock:
            clock.monotonic.return_value = 100.
            await self.panel.command("listen",self.request)
            await self.panel.command("listen",dict(self.request,delta_ms=0))
            self.stop()
            with self.assertRaises(Problem):
                await self.panel.command("update",self.update)
            self.room.can_measure.return_value = True
            await self.panel.command("listen",self.request)
            self.stop()
            clock.monotonic.return_value = 1890.
            await self.panel.command("listen",self.release)
            clock.monotonic.return_value = 1900.
            with self.assertRaises(Problem):
                await self.panel.command("update",self.update)
        self.runtime.commit.assert_not_awaited()


class Devices(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.file=Path(tmp.name)/"bridge.json"
        self.store=Store(options(),self.file)
        self.home=Home("DO_NOT_EXPOSE")
        self.adv=Mock(withdraw=AsyncMock(),_records={})
        self.runtime=Runtime(self.home,self.adv,Mock(port=12345,outputs={}))
        self.panel=Panel(self.runtime,self.store)
        self.panel.network = NETWORK
        self.panel.catalog=AsyncMock(return_value=[
            dict(name="Kitchen",entity="media_player.c"),
            dict(name="Echo",entity="media_player.a")])
        self.enterContext(patch.object(self.runtime,"free_port",return_value=True))
        self.enterContext(patch.object(self.runtime,"visible",return_value=True))
        self.enterContext(patch("bridge.Receiver.start",new_callable=AsyncMock))
        self.enterContext(patch("bridge.Output",side_effect=lambda *a:Mock(gaps=0,drops=0,last=None)))
        self.addAsyncCleanup(self.close)
        for k,cfg in self.store.devices.items():
            await self.runtime.open_room(k,cfg,self.store.settings)

    async def close(self):
        for key in list(self.runtime.rooms):
            await self.runtime.close_room(key)

    async def add(self):
        await self.panel.command("add",dict(name="Küche",entity="media_player.c",revision=0))
        return next(key for key in self.runtime.rooms if key.startswith("zone_"))

    def gate(self, key="echo", **changes):
        room = self.runtime.rooms[key]
        data = dict(id=key, instance=room.instance, revision=self.store.revision,
                    session=room.session, owner="0123456789abcdef"*2, muted=True, probe_ms=0)
        return {**data, **changes}

    def active_room(self, key="echo"):
        room = self.runtime.rooms[key]
        room.wanted = room.rx.playing = room.rx.active = room.receiving = True
        # A live output has already filled the receiver's reserve.
        room.deliver(bytes((48 * room.listen_reserve + 128) * 8))
        room.output.last = time.monotonic()
        return room

    async def test_managed_radio_joins_existing_ha_connection_after_late_start(self):
        await self.runtime.close_room("radio")
        self.home.ws=Mock(send=AsyncMock())
        self.home.watching.add("media_player.a")
        self.home.ready.set()
        await self.runtime.retry("radio",self.store.devices["radio"],self.store.settings)
        self.assertIn("media_player.b",self.home.watching)
        first=json.loads(self.home.ws.send.await_args.args[0])
        self.assertEqual(first["type"],"subscribe_entities")
        self.assertEqual(first["entity_ids"],["media_player.b"])
        self.home.change({"a":{"media_player.b":{"s":"idle","a":{}}}})
        self.assertTrue(self.runtime.rooms["radio"].snapshot()["online"])
        with patch("bridge.Receiver.healthy",True):
            await self.runtime.check(self.store)
            self.home.ws.send.assert_awaited_once()
            self.home.watching.discard(self.home.subscriptions.pop(first["id"]))
            await self.runtime.check(self.store)
            self.assertEqual(self.home.ws.send.await_count,2)
            self.assertIn("media_player.b",self.home.watching)

    async def test_device_lifecycle_and_reload(self):
        first=self.runtime.rooms["echo"]
        key=await self.add()
        third=self.runtime.rooms[key]
        self.assertEqual(len(self.runtime.rooms),3)
        self.assertEqual(third.port,17600)
        self.assertTrue(third.local)
        self.assertEqual(third.rx.advance_ms,RESERVE_MS)
        state=await self.panel.status()
        self.assertEqual(state["players"],[])
        self.assertNotIn("DO_NOT_EXPOSE",json.dumps(state))
        self.assertNotIn("provider",self.file.read_text())
        self.assertEqual(self.file.stat().st_mode & 0o777,0o600)
        await self.panel.command("update",dict(id=key,latency_ms=34,revision=1))
        copy=Store(options(),self.file)
        self.assertEqual(copy.devices[key]["latency_ms"],34)
        self.assertEqual(copy.devices[key]["port"],third.port)
        await self.panel.command("delete",dict(id=key,revision=2))
        self.assertIs(first,self.runtime.rooms["echo"])
        self.assertEqual(len(self.runtime.rooms),2)
        self.assertEqual(len(Store(options(),self.file).devices),2)
        self.assertNotIn("media_player.c",self.home.rooms)

    async def test_protect_originals_reject_stale_duplicate_or_unavailable(self):
        for verb,data in (("delete",dict(id="echo")),("update",dict(id="echo",revision=1)),
                          ("add",dict(entity="media_player.a",name="A")),
                          ("add",dict(entity="media_player.c",name="digitradio")),
                          ("add",dict(entity="media_player.other",name="Radio")),
                          ("update",dict(id="radio",latency_ms=True)),
                          ("update",dict(id="radio",latency_ms=-2200)),
                          ("settings",dict(adaptive_timing="yes")),
                          ("update",dict(id="echo",name="unsafe\nname"))):
            with self.assertRaises(Problem):
                await self.panel.command(verb,data)
        self.assertFalse(self.file.exists())

    async def test_active_device_static_others_independent(self):
        room=self.runtime.rooms["radio"]
        room.wanted=True
        with self.assertRaises(Problem):
            await self.panel.command("update",dict(id="radio",name="Radio"))
        with self.assertRaises(Problem):
            await self.panel.command("settings",dict(adaptive_timing=False))
        await self.add()
        self.assertIs(room,self.runtime.rooms["radio"])
        self.assertTrue(room.wanted)

    async def test_ui_overrides_and_supervisor_changes(self):
        await self.panel.command("update",dict(id="radio",name="Radio",latency_ms=-801))
        self.assertEqual(Store(options(),self.file).devices["radio"]["latency_ms"],-801)
        manual=options()
        manual["radio"]["latency_ms"]=-800
        after=Store(manual,self.file)
        self.assertEqual(after.devices["radio"]["name"],"Radio")
        self.assertEqual(after.devices["radio"]["latency_ms"],-800)
        await self.panel.command("settings",dict(adaptive_timing=False,buffer_correction=False))
        self.assertEqual(self.runtime.rooms["echo"].rx.advance_ms,0)
        self.assertFalse(self.runtime.rooms["echo"].rx.guard.enabled)

    async def test_supervisor_roundtrip_does_not_revive_stale_calibration(self):
        await self.panel.command("update",dict(id="radio",name="Radio",latency_ms=-801))
        custom = options()
        custom["radio"]["latency_ms"] = -800
        active = Store(custom,self.file)
        active.reconcile()
        self.assertEqual(active.revision,2)
        active.reconcile()
        self.assertEqual(active.revision,2)
        back = Store(options(), self.file)
        self.assertEqual(back.devices["radio"]["latency_ms"],-850)
        self.assertEqual(back.devices["radio"]["name"],"Radio")
        self.assertEqual(back.devices["echo"]["latency_ms"],100)
        self.assertNotIn("provider",self.file.read_text())

    async def test_failure_does_not_save_or_interrupt_others(self):
        radio=self.runtime.rooms["radio"]
        with patch("bridge.Receiver.start",side_effect=[RuntimeError(),None]):
            with self.assertRaises(Problem):
                await self.panel.command("update",dict(id="echo",name="Should rollback"))
        self.assertEqual(self.runtime.rooms["echo"].name,"Testlautsprecher")
        self.assertIs(radio,self.runtime.rooms["radio"])
        with patch.object(self.store,"save",side_effect=OSError):
            with self.assertRaises(Problem):
                await self.add()
        self.assertEqual(set(self.runtime.rooms),{"radio","echo"})
        self.assertFalse(self.file.exists())

    async def test_mute_only_during_own_session_auto_expires(self):
        r=self.runtime.rooms["echo"]
        with self.assertRaises(Problem):
            await self.panel.command("mute",self.gate())
        r.wanted=r.rx.playing=r.rx.active=r.receiving=True
        with patch("bridge.time") as clock:
            clock.monotonic.return_value=100.
            pcm = b'abcdefgh' * (48 * r.listen_reserve + 128)
            r.deliver(pcm)
            r.output.last = 99.99
            await self.panel.command("mute",self.gate())
            r.deliver(b'abcdefgh'*128)
            r.output.send.assert_called_with(bytes(1024))
            clock.monotonic.return_value=111.
            # The simulated delivery gap refills the reserve before resuming.
            r.deliver(pcm)
            r.output.send.assert_called_with(b'abcdefgh'*128)
            self.assertIsNone(r.measurement_owner)
            self.assertIsNone(r._probe_timer)
            r.output.last = 110.99
            await self.panel.command("mute",self.gate())
            r.flush()
            self.assertEqual(r.mute_until,0)
            self.assertIsNone(r.measurement_owner)
            self.assertFalse(r.receiving)

    async def test_probe_only_in_live_session_after_reference(self):
        r=self.active_room("radio")
        r.session=3
        async def change(muted=False, probe=0, session=3):
            return await self.panel.command("mute",self.gate("radio",muted=muted,session=session,probe_ms=probe))
        with self.assertRaises(Problem):
            await change(probe=220)
        await change(muted=True)
        for invalid in (-1, 200, 220.0, False, None, "240", 8000):
            with self.assertRaises(Problem):
                await change(probe=invalid)
        with self.assertRaises(Problem):
            await change(probe=260,session=2)
        with self.assertRaises(Problem):
            await change(muted=True,probe=240)
        self.assertTrue(r.snapshot()["muted"])
        await change(probe=240)
        self.assertEqual(r.snapshot()["probe_ms"],240)
        self.assertFalse(r.snapshot()["muted"])
        self.assertEqual(self.store.devices["radio"]["latency_ms"],-850)
        await change()
        self.assertEqual(r.snapshot()["probe_ms"],0)
        self.assertFalse(self.file.exists())

    async def test_stale_mute_and_release_rejected(self):
        r=self.active_room()
        r.session=4
        for mute in (True,False):
            with self.assertRaises(Problem):
                await self.panel.command("mute",self.gate(muted=mute,session=3))
        self.assertEqual(r.mute_until,0)

    async def test_wide_probes_require_the_same_gate_and_preserve_offsets(self):
        room = self.active_room("radio")
        for delay in (450,480,420):
            gate = self.gate("radio", muted=False, probe_ms=delay)
            with self.assertRaises(Problem):
                await self.panel.command("mute",gate)
            await self.panel.command("mute",self.gate("radio"))
            await self.panel.command("mute",gate)
            self.assertEqual(room.snapshot()["probe_ms"],delay)
            self.assertEqual(len(room._probe),delay * 48 * 8)
            await self.panel.command("mute",dict(gate,probe_ms=0))
            self.assertFalse(room._probe)
            self.assertIsNone(room.measurement_owner)
        self.assertFalse(self.file.exists())
        self.assertEqual(self.store.devices,options())

    async def test_listen_and_save_round_trip_with_room_lifecycle(self):
        room = self.active_room("echo")
        room.session = 4
        scope = dict(id="echo",revision=0,instance=room.instance,session=room.session)
        listen = dict(scope,owner="c"*32,delta_ms=20,release=False)
        await self.panel.command("listen",listen)
        with self.assertRaises(Problem):
            await self.panel.command("mute",self.gate())
        self.assertNotIn(listen["owner"],json.dumps(self.panel.measurement_status()))
        self.assertEqual(room.rx.offset_ms,100)
        self.assertFalse(self.file.exists())
        room.rx.active = False
        room.event("stop",None)
        await self.panel.command("listen",dict(listen,release=True,delta_ms=0))
        update = dict(scope,audition=True,entity=room.entity,previous_ms=100,latency_ms=120)
        await self.panel.command("update",update)
        self.assertEqual(self.runtime.rooms["echo"].rx.offset_ms,120)
        self.assertEqual(Store(options(),self.file).devices["echo"]["latency_ms"],120)
        self.assertNotIn(listen["owner"],self.file.read_text())
        self.assertEqual(self.runtime.rooms["radio"].rx.offset_ms,-850)

    async def test_live_room_releases_early_preview_on_expiry_and_excludes_measurement(self):
        room = self.active_room("radio")
        room.session = 4
        listen = dict(id="radio",revision=0,instance=room.instance,session=4,
                      owner="a"*32,delta_ms=-room.listen_reserve,release=False)
        with patch("bridge.time") as clock:
            clock.monotonic.return_value = room.output.last
            await self.panel.command("listen",listen)
            self.assertTrue(room.snapshot()["listening"])
            self.assertEqual(room.snapshot()["listen_ms"],-room.listen_reserve)
            with self.assertRaises(Problem):
                await self.panel.command("mute",self.gate("radio"))
            clock.monotonic.return_value += 20
            room.output.last = clock.monotonic.return_value
            await self.panel.command("mute",self.gate("radio"))
            self.assertFalse(room.snapshot()["listening"])
            self.assertEqual(room.snapshot()["listen_ms"],0)
            with self.assertRaises(Problem):
                await self.panel.command("listen",listen)
            await self.panel.command("listen",dict(listen,delta_ms=0,release=True))
            self.assertTrue(room.snapshot()["muted"])
        self.assertFalse(self.file.exists())

    async def test_fast_measurement_status_avoids_player_catalog(self):
        r = self.active_room()
        r.rx.guard.gaps = 3
        with patch("aiohttp.web_request.BaseRequest.remote",NETWORK.peer):
            async with TestClient(TestServer(self.panel.app())) as client:
                response = await client.get("/api/measurement_status")
                self.assertEqual(response.status, 200)
                self.assertEqual(response.headers["Cache-Control"], "no-store")
                state = await response.json()
        self.panel.catalog.assert_not_awaited()
        self.assertNotIn("players", state)
        full = await self.panel.status()
        self.assertEqual(state, {key:full[key] for key in ("version","revision","devices")})
        device = state["devices"][0]
        self.assertEqual(device["input_gaps"], 3)
        self.assertEqual(device["instance"], r.instance)
        self.assertRegex(r.instance, r"^[a-f0-9]{32}$")
        self.assertTrue(device["measurable"])

    async def test_gate_scope_required_and_receiver_restart_invalidates_old_requests(self):
        old = self.active_room()
        gate = self.gate()
        for field in ("owner","session","revision","instance"):
            with self.assertRaises(Problem):
                await self.panel.command("mute",{k:v for k,v in gate.items() if k != field})
        for invalid in ({"owner":"A"*32}, {"owner":"f"*31}, {"owner":12},
                        {"session":False}, {"revision":False}, {"revision":1}):
            with self.assertRaises(Problem):
                await self.panel.command("mute",{**gate, **invalid})
        await self.runtime.close_room("echo")
        await self.runtime.open_room("echo", self.store.devices["echo"], self.store.settings)
        new = self.active_room()
        self.assertNotEqual(old.instance, new.instance)
        self.assertEqual(old.session, new.session)
        for muted in (True,False):
            with self.assertRaises(Problem):
                await self.panel.command("mute",dict(gate, muted=muted))
        self.assertIsNone(new.measurement_owner)

    async def test_gate_is_exclusive_through_probe_and_release_ignores_unrelated_edit(self):
        r = self.active_room()
        gate = self.gate()
        with self.assertLogs("bridge.ui",level="INFO") as logs:
            await self.panel.command("mute",gate)
            for phase in ("reference", "probe"):
                if phase == "probe":
                    await self.panel.command("mute",dict(gate, muted=False, probe_ms=240))
                for muted,probe in ((True,0),(False,220),(False,0)):
                    with self.assertRaises(Problem):
                        await self.panel.command("mute",self.gate(owner="a"*32, muted=muted, probe_ms=probe))
                with self.assertRaises(Problem):
                    await self.panel.command("mute",gate)
                self.assertEqual(r.snapshot()["muted"],phase == "reference")
                self.assertEqual(r.snapshot()["probe_ms"],240 if phase == "probe" else 0)
                self.assertNotIn(gate["owner"],json.dumps(self.panel.measurement_status()))
            await self.panel.command("update",dict(id="radio",name="Radio"))
            self.assertEqual(self.store.revision,1)
            async with self.panel.lock:
                await self.panel.command("mute",dict(gate, muted=False))
            self.assertIsNone(r.measurement_owner)
            self.assertFalse(r.snapshot()["probe_ms"])
            self.assertFalse(r.snapshot()["muted"])
        self.assertNotIn(gate["owner"],str(logs.output))

    async def test_expired_probe_can_be_released_without_stealing_next_lease(self):
        r = self.active_room()
        with patch("bridge.time") as clock:
            clock.monotonic.return_value = r.output.last = 100.
            await self.panel.command("mute", self.gate())
            await self.panel.command("mute", self.gate(muted=False, probe_ms=260))
            clock.monotonic.return_value = r.output.last = 110.
            self.assertFalse(r.snapshot()["probe_ms"])
            self.assertIsNone(r.measurement_owner)
            await self.panel.command("mute", self.gate(muted=False))
            await self.panel.command("mute", self.gate(owner="b"*32))
            with self.assertRaises(Problem):
                await self.panel.command("mute", self.gate(muted=False))
            self.assertTrue(r.snapshot()["muted"])
            r.state_change("paused", {"media_content_id":r.uri})
            self.assertIsNone(r.measurement_owner)
            self.assertFalse(r.snapshot()["muted"])
        self.assertFalse(self.file.exists())

    async def test_opt_in_report_is_log_only_even_after_stop(self):
        room = self.active_room()
        room.session = 4
        await self.panel.command("mute", self.gate())
        report = dict(id="echo", instance=room.instance, revision=0, session=4, result="ok",
                      rounds=[dict(probe_ms=220, code="reference"),
                              dict(probe_ms=260, code="ok", ms=-21, pairs=2, attempts=3),
                              dict(probe_ms=240, code="ok", ms=-22, pairs=4, attempts=4),
                              dict(probe_ms=220, code="ok", ms=-23, pairs=3, attempts=3)])
        before = (room.measurement_owner, room.mute_until, room._probe_timer)
        with patch("aiohttp.web_request.BaseRequest.remote",NETWORK.peer):
            async with TestClient(TestServer(self.panel.app())) as client:
                with self.assertLogs("bridge.ui",level="INFO") as logs:
                    response = await client.post("/api/report",json=report,headers={"X-Bridge":"1"})
                    self.assertEqual(await response.json(), {"ok":True})
        self.assertEqual([r.getMessage() for r in logs.records], [
            "Calibration report echo session 4 result=ok rounds=220ms=reference "
            "260ms=ok(-21ms,2/3) 240ms=ok(-22ms,4/4) 220ms=ok(-23ms,3/3)"])
        self.assertEqual(before, (room.measurement_owner, room.mute_until, room._probe_timer))
        room.event("stop",None)
        await self.panel.command("report",dict(report,result="interrupted",rounds=[]))
        for code in ("weak","target","ambiguous","unstable","outside","clipping","interrupted"):
            await self.panel.command("report",dict(report,result="failed",rounds=[dict(probe_ms=240, code=code)]))
        self.assertFalse(self.file.exists())
        self.assertEqual(self.store.revision,0)
        self.assertEqual(self.store.devices,options())

    async def test_report_optional_mode_and_level_pairs_for_all_rounds(self):
        room = self.runtime.rooms["radio"]
        report = dict(id="radio", instance=room.instance, revision=0, session=room.session)
        tone = [dict(probe_ms=450, code="coarse", ms=851, pairs=3, attempts=4, ref_db=-75, pair_db=-61),
                dict(probe_ms=480, code="ok", ms=22, pairs=3, attempts=3, shift_ms=-2, ref_db=-42, pair_db=-31),
                dict(probe_ms=420, code="ambiguous", peaks_ms=[105], ref_db=-120, pair_db=0)]
        music = [dict(probe_ms=450, code="weak"),
                 dict(probe_ms=450, code="music", lag_ms=505, ref_db=-56, pair_db=-47)]
        with self.assertLogs("bridge.ui",level="INFO") as logs:
            await self.panel.command("report",dict(report,mode="tone",result="failed",rounds=tone))
            await self.panel.command("report",dict(report,mode="music",result="music",rounds=music))
        self.assertEqual([r.getMessage() for r in logs.records], [
            "Calibration report radio session 0 mode=tone result=failed rounds="
            "450ms=coarse(+851ms,3/4),ref_db=-75,pair_db=-61 "
            "480ms=ok(+22ms,3/3),shift_ms=-2,ref_db=-42,pair_db=-31 "
            "420ms=ambiguous,peaks_ms=[105],ref_db=-120,pair_db=0",
            "Calibration report radio session 0 mode=music result=music rounds="
            "450ms=weak 450ms=music(lag_ms=505),ref_db=-56,pair_db=-47"])
        await self.panel.command("report",dict(report,result="failed",rounds=music))
        await self.panel.command("report",dict(report,mode="tone",result="interrupted",rounds=[]))
        self.assertFalse(self.file.exists())
        self.assertEqual(self.store.devices,options())

    async def test_report_rejects_incomplete_levels_invalid_modes_and_extra_microphone_data(self):
        room = self.runtime.rooms["radio"]
        report = dict(id="radio", instance=room.instance, revision=0, session=room.session, result="failed")
        row = dict(probe_ms=450,code="music",lag_ms=525,ref_db=-42,pair_db=-38)
        with self.assertNoLogs("bridge.ui",level="INFO"):
            for mode in ("music\nprivate","MUSIC",False,None,["tone"],{}):
                with self.assertRaises(Problem):
                    await self.panel.command("report",dict(report,mode=mode,rounds=[row]))
            invalid = [dict(row,mic_id="private"),dict(row,audio=[0]),dict(row,shift_ms=0),
                       dict(row,peaks_ms=[]),dict(row,mode="tone")]
            for key in ("ref_db","pair_db"):
                invalid.append({k:v for k,v in row.items() if k != key})
                invalid.extend(dict(row,**{key:x}) for x in (-121,1,False,-20.,None,"-20",[-20],{}))
            for item in invalid:
                with self.assertRaises(Problem):
                    await self.panel.command("report",dict(report,mode="music",rounds=[row,item]))
            with self.assertRaises(Problem):
                await self.panel.command("report",dict(report,mode="music",rounds=[row],mic_id="private"))

    async def test_music_report_logs_only_raw_absolute_lags_and_allows_retry(self):
        room = self.runtime.rooms["radio"]
        room.session = 4
        scope = dict(id="radio", instance=room.instance, revision=0, session=4)
        rows = [dict(probe_ms=450, code="weak"),
                dict(probe_ms=480, code="music", lag_ms=505),
                dict(probe_ms=420, code="music", lag_ms=445),
                dict(probe_ms=450, code="music", lag_ms=475)]
        with self.assertLogs("bridge.ui",level="INFO") as logs:
            await self.panel.command("report",dict(scope,result="music",rounds=rows))
        self.assertEqual([r.getMessage() for r in logs.records], [
            "Calibration report radio session 4 result=music rounds=450ms=weak "
            "480ms=music(lag_ms=505) 420ms=music(lag_ms=445) 450ms=music(lag_ms=475)"])
        for result in ("failed","interrupted"):
            await self.panel.command("report",dict(scope,result=result,rounds=[
                dict(probe_ms=450,code="music",lag_ms=80),
                dict(probe_ms=480,code="ambiguous"),
                dict(probe_ms=420,code="music",lag_ms=900)]))
        self.assertFalse(self.file.exists())
        self.assertEqual(self.store.revision,0)
        self.assertEqual(self.store.devices,options())

    async def test_music_report_rejects_extra_metadata_short_probes_and_bad_lags(self):
        room = self.runtime.rooms["radio"]
        scope = dict(id="radio", instance=room.instance, revision=0, session=room.session)
        row = dict(code="music",probe_ms=450,lag_ms=405)
        invalid = [{k:v for k,v in row.items() if k != field} for field in row]
        invalid += [dict(row,lag_ms=x) for x in (-400,0,79,901,400.,True,None,"400",[400])]
        invalid += [dict(row,probe_ms=x) for x in (220,240,260,360,450.)]
        invalid += [dict(row,shift_ms=0),dict(row,peaks_ms=[]),dict(row,ms=5),
                    dict(row,audio=[0]),dict(row,label="private"),dict(row,code="weak"),
                    dict(probe_ms=420,code="ok",ms=10,pairs=3,attempts=4)]
        with self.assertNoLogs("bridge.ui",level="INFO"):
            for item in invalid:
                with self.assertRaises(Problem):
                    await self.panel.command("report",dict(scope,result="music",rounds=[row,item]))
            for result in ("ok","wide"):
                with self.assertRaises(Problem):
                    await self.panel.command("report",dict(scope,result=result,rounds=[row]))

    async def test_wide_report_is_diagnostic_and_never_extends_save_limit(self):
        room = self.runtime.rooms["radio"]
        room.session = 4
        scope = dict(id="radio", instance=room.instance, revision=0, session=4)
        report = dict(scope, result="wide", rounds=[
            dict(probe_ms=450, code="target", peaks_ms=[-500,-19,0,820], shift_ms=150),
            dict(probe_ms=480, code="ok", ms=-250, pairs=2, attempts=3, shift_ms=-150),
            dict(probe_ms=420, code="ok", ms=-249, pairs=3, attempts=3),
            dict(probe_ms=450, code="ok", ms=-251, pairs=3, attempts=4)])
        with self.assertLogs("bridge.ui",level="INFO") as logs:
            await self.panel.command("report",report)
        self.assertEqual([r.getMessage() for r in logs.records], [
            "Calibration report radio session 4 result=wide rounds="
            "450ms=target,peaks_ms=[-500,-19,0,820],shift_ms=+150 "
            "480ms=ok(-250ms,2/3),shift_ms=-150 420ms=ok(-249ms,3/3) 450ms=ok(-251ms,3/4)"])
        await self.panel.command("report",dict(scope,result="failed",rounds=[
            dict(probe_ms=450,code="ambiguous",peaks_ms=[],shift_ms=0),
            dict(probe_ms=420,code="ok",ms=320,pairs=2,attempts=2),
            dict(probe_ms=480,code="ok",ms=-320,pairs=2,attempts=2)]))
        for delta in (-320,-250,-181,181,250,320):
            with self.assertRaises(Problem):
                await self.panel.command("update",dict(scope,calibration=True,entity=room.entity,
                                                       previous_ms=-850,latency_ms=-850+delta))
        self.assertFalse(self.file.exists())
        self.assertEqual(self.store.devices,options())

    async def test_coarse_report_at_zero_is_diagnostic_only(self):
        await self.panel.command("update",dict(id="radio",revision=0,latency_ms=0))
        room = self.runtime.rooms["radio"]
        room.session = 4
        scope = dict(id="radio",instance=room.instance,revision=self.store.revision,session=4)
        row = dict(code="coarse",probe_ms=450,ms=850,pairs=3,attempts=4,shift_ms=-7)
        before = self.file.read_bytes()
        with self.assertLogs("bridge.ui",level="INFO") as logs:
            await self.panel.command("report",dict(scope,result="wide",rounds=[
                row, dict(row,probe_ms=480,ms=851),dict(row,probe_ms=420,ms=849)]))
        self.assertIn("450ms=coarse(+850ms,3/4),shift_ms=-7",logs.records[0].getMessage())
        for ms in (-1450,-321,321,1450):
            await self.panel.command("report",dict(scope,result="failed",rounds=[
                dict(code="coarse",probe_ms=420,ms=ms,pairs=3,attempts=3),
                dict(code="ambiguous",probe_ms=480)]))
            with self.assertRaises(Problem):
                await self.panel.command("update",dict(scope,calibration=True,entity=room.entity,
                                                       previous_ms=0,latency_ms=-ms))
        self.assertEqual(self.file.read_bytes(),before)
        self.assertEqual(self.store.devices["radio"]["latency_ms"],0)

    async def test_coarse_report_rejects_short_probes_and_insufficient_evidence(self):
        room = self.runtime.rooms["radio"]
        report = dict(id="radio",instance=room.instance,revision=0,session=room.session,result="failed")
        row = dict(code="coarse",probe_ms=450,ms=-850,pairs=3,attempts=4)
        invalid = [dict(row,ms=x) for x in (-1451,-320,0,320,1451,850.,True)]
        invalid += [dict(row,probe_ms=x) for x in (220,240,260,360)]
        invalid += [dict(row,pairs=2),dict(row,pairs=4,attempts=3),dict(row,attempts=5),
                    dict(row,peaks_ms=[]),dict(row,shift_ms=-151),dict(row,mic="label")]
        with self.assertNoLogs("bridge.ui",level="INFO"):
            for item in invalid:
                with self.assertRaises(Problem):
                    await self.panel.command("report",dict(report,rounds=[row,item]))
            for result in ("ok","interrupted","coarse"):
                with self.assertRaises(Problem):
                    await self.panel.command("report",dict(report,result=result,rounds=[row]))

    async def test_wide_report_rejects_invalid_peaks_shifts_and_residuals(self):
        room = self.runtime.rooms["radio"]
        bad = dict(probe_ms=420,code="ambiguous")
        good = dict(probe_ms=450,code="ok",ms=200,pairs=3,attempts=3)
        report = dict(id="radio",instance=room.instance,revision=0,session=room.session,result="failed")
        invalid = [dict(good,peaks_ms=[]),dict(good,ms=-321),dict(good,ms=321),dict(good,probe_ms=220),
                   dict(bad,peaks_ms=[0],label="extra"),dict(bad,ms=20),dict(bad,probe_ms=450.)]
        for peaks in (None, {}, "0", [1,2,3,4,5], [True], [-501], [821], [0.0], ["mic"]):
            invalid.append(dict(bad,peaks_ms=peaks))
        for shift in (-151,151,False,None,1.0,"label"):
            invalid.extend(dict(row,shift_ms=shift) for row in (good,bad))
        with self.assertNoLogs("bridge.ui",level="INFO"):
            for row in invalid:
                with self.assertRaises(Problem):
                    await self.panel.command("report",dict(report,rounds=[good,row]))

    async def test_report_rejects_stale_metadata_free_text_and_invalid_numbers_without_logging(self):
        room = self.runtime.rooms["radio"]
        row = dict(probe_ms=220, code="ok", ms=0, pairs=3, attempts=3)
        good = dict(id="radio", instance=room.instance, revision=0, session=room.session,
                    result="ok", rounds=[row])
        invalid = [{k:v for k,v in good.items() if k != field} for field in good]
        for changes in (dict(id="echo"), dict(id="bogus"), dict(instance="a"*32),
                        dict(revision=1), dict(session=1), dict(session=False), dict(revision=0.),
                        dict(microphone="label"), dict(result="ok\nspoof"), dict(rounds=[row]*5),
                        dict(rounds={}), dict(rounds=[None]), dict(rounds=[dict(probe_ms=220,code="ok")])):
            invalid.append({**good, **changes})
        for changes in (dict(browser="private"), dict(code="weak"), dict(code=["ok"]),
                        dict(code="ok\nspoof"), dict(probe_ms=230), dict(probe_ms=220.0),
                        dict(ms=181), dict(ms=-181), dict(ms=True), dict(ms=1.0), dict(ms="12"),
                        dict(pairs=1), dict(pairs=4), dict(attempts=5), dict(attempts=3.0)):
            invalid.append(dict(good, rounds=[row, {**row, **changes}]))
        with self.assertNoLogs("bridge.ui",level="INFO"):
            for report in invalid:
                with self.assertRaises(Problem):
                    await self.panel.command("report",report)
        self.assertFalse(self.file.exists())
        self.assertEqual(self.store.devices,options())

    async def test_save_proposal_checks_device_identity_base_and_idle_state(self):
        room = self.runtime.rooms["radio"]
        room.session = 4
        update = dict(id="radio", revision=0, instance=room.instance, calibration=True, session=4,
                      entity=room.entity, previous_ms=-850, latency_ms=-835)
        for field in ("previous_ms", "latency_ms", "revision", "instance", "entity", "session"):
            with self.assertRaises(Problem):
                await self.panel.command("update",{k:v for k,v in update.items() if k != field})
        for invalid in ({"calibration":1}, {"name":"Changed"}, {"entity":"media_player.a"},
                        {"instance":"c"*32}, {"revision":1}, {"previous_ms":-849},
                        {"latency_ms":-1031}, {"latency_ms":-669}, {"latency_ms":-835.0},
                        {"session":3}, {"latency_ms":-847}):
            with self.assertRaises(Problem):
                await self.panel.command("update",{**update, **invalid})
        for state in ("playing", "buffering"):
            room.state = state
            with self.assertRaises(Problem):
                await self.panel.command("update",update)
        room.state = "idle"
        room.rx.active = True
        with self.assertRaises(Problem):
            await self.panel.command("update",update)
        room.rx.active = False
        self.assertFalse(self.file.exists())
        self.assertEqual(self.store.devices["radio"]["latency_ms"],-850)
        await self.panel.command("update",update)
        copy = Store(options(),self.file)
        self.assertEqual(copy.devices["radio"]["latency_ms"],-835)
        self.assertEqual(copy.devices["radio"]["name"],"DigitRadio")
        self.assertEqual(copy.devices["echo"]["latency_ms"],100)
        self.assertNotIn(room.instance, self.file.read_text())
        self.assertNotEqual(self.runtime.rooms["radio"].instance, room.instance)
        with self.assertRaises(Problem):
            await self.panel.command("update",update)

    async def test_timeline_cancelled_before_stop(self):
        r=self.runtime.rooms["radio"]
        r.event("start",None)
        r.pcm(bytes(3072))
        self.assertGreater(r.snapshot()["buffered_ms"],0)
        r.event("stop",None)
        await asyncio.sleep(.035)
        r.output.send.assert_not_called()
        self.assertEqual(r.snapshot()["buffered_ms"],0)
        self.assertEqual(r.rx.offset_ms,-850)

    async def test_ingress_not_exposed_and_security(self):
        async with TestClient(TestServer(self.panel.app())) as client:
            response=await client.get("/api/status",headers={"X-Forwarded-For":NETWORK.peer})
            self.assertEqual(response.status,403)
            with patch("aiohttp.web_request.BaseRequest.remote",NETWORK.peer):
                for path in ("/","/app.js","/style.css","/meter.js","/api/status"):
                    r=await client.get(path)
                    self.assertEqual(r.status,200,path)
                    self.assertIn("no-store",r.headers["Cache-Control"])
                    self.assertTrue(await r.read())
                self.assertEqual((await client.get("/bridge.py")).status,404)
                self.assertEqual((await client.post("/api/add",json={})).status,403)
                r=await client.post("/api/add",json={"name":"Test","entity":"media_player.c"},
                                    headers={"X-Bridge":"1"})
                self.assertEqual(r.status,200)
                self.assertTrue((await r.json())["ok"])

    async def test_stream_lifecycle(self):
        async with LiveServer() as server,ClientSession() as session:
            stream=LocalOutput(server)
            stream.begin()
            first=stream.uri
            self.assertTrue(stream.owns("builtin://radio/"+first))
            self.assertFalse(stream.owns("spotify://other"))
            self.assertEqual((await session.head(first)).status,200)
            async with session.get(first) as response:
                self.assertEqual(await response.content.readexactly(44),HEADER)
                samples=b"audio123"*1024
                stream.send(samples)
                self.assertEqual(await response.content.readexactly(len(samples)),samples)
                stream.close()
                self.assertEqual(await response.read(),b"")
            stream.begin()
            self.assertNotEqual(first,stream.uri)
            self.assertEqual((await session.get(first)).status,404)
            stream.close()

    async def test_extra_player_only_owns_its_stream(self):
        room=self.runtime.rooms[await self.add()]
        room.state_change("idle",{})
        self.assertFalse(room.ours)
        room.event("start",None)
        self.assertTrue(room.uri.startswith(f"http://{LOOPBACK}:"))
        room.state_change("playing",{"media_content_id":"builtin://radio/"+room.uri})
        self.assertTrue(room.ours)
        room.state_change("playing",{"media_content_id":"spotify:track:song"})
        self.assertTrue(room.yielded)
        self.assertFalse(self.runtime.live.outputs)
        room.event("stop",None)

    async def test_unhealthy_player_stops_without_affecting_other_room(self):
        radio=self.runtime.rooms["radio"]
        echo=self.runtime.rooms["echo"]
        echo.rx.active=True
        echo.event("start",None)
        echo.state_change("playing",{"media_content_id":echo.uri})
        original=self.home.call
        checked=[]
        async def verify(*args, **kwargs):
            self.assertIn(echo.entity,self.home.rooms)
            checked.append(args)
            return await original(*args,**kwargs)
        self.home.call=verify
        await self.runtime.close_room("echo")
        self.assertIn((echo.entity,"media_stop"),checked)
        self.assertNotIn(echo.entity,self.home.rooms)
        self.assertIs(self.runtime.rooms["radio"],radio)
        self.assertFalse(radio.closing)

    async def test_extra_subscription_removed_with_device(self):
        socket=self.home.ws=Mock(send=AsyncMock())
        key=await self.add()
        subscribed=json.loads(socket.send.await_args.args[0])
        self.assertEqual(subscribed["entity_ids"],["media_player.c"])
        await self.panel.command("delete",dict(id=key))
        removed=json.loads(socket.send.await_args.args[0])
        self.assertEqual(removed["subscription"],subscribed["id"])
        self.assertFalse(self.home.subscriptions)
        self.assertNotIn("media_player.c",self.home.watching)
