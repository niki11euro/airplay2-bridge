"""Lifecycle and group simulation with a real Sendspin connection, no LAN sockets."""
from directnetwork import LOOPBACK, PRIVATE_LANS
import asyncio
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

from aiohttp import ClientSession
from . import test_dlna_control as fixture
from .companion import Companion, renderer_id, reply, stored_identity
from .dlna_control import DlnaError
from .fake_source import Source
from .relay import AudioCodec, Relay

LOCAL=LOOPBACK
ENTITY=f"media_player.digitradio580_{bytes(range(10, 16)).hex()}"

def room(name):
    return SimpleNamespace(entity=name,state="idle",closing=False,wanted=False,rx=SimpleNamespace(active=False))

async def until(predicate):
    async with asyncio.timeout(5):
        while not predicate():
            await asyncio.sleep(.01)

class Trial(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.rooms={"radio":room(ENTITY),"echo":room("media_player.echo")}
        self.test=Companion(SimpleNamespace(rooms=self.rooms),LOCAL,Path(self.tmp.name)/"store")

    def test_exact_identity_and_location(self):
        udn=renderer_id(ENTITY)
        self.assertTrue(udn.endswith(ENTITY.rsplit("_", 1)[1].upper()))
        with self.assertRaises(ValueError):
            renderer_id(ENTITY+"-other")
        packet=('HTTP/1.1 200 OK\r\nUsN: '+udn+f'::renderer\r\nLOCATION: http://{PRIVATE_LANS[-1][8]}:8080/dd.xml\r\n').encode()
        self.assertTrue(reply(packet,str(PRIVATE_LANS[-1][8]),udn))
        self.assertIsNone(reply(packet,str(PRIVATE_LANS[-1][9]),udn))
        self.assertIsNone(reply(packet,str(PRIVATE_LANS[-1][8]),udn+"1"))
        for key in (b"/private",b"/dd.xml?query"):
            self.assertIsNone(reply(packet.replace(b"/dd.xml",key),str(PRIVATE_LANS[-1][8]),udn))

    async def test_inactive_and_validation(self):
        t=self.test
        self.assertFalse(t.status()["active"])
        self.assertFalse(t.status()["adjustable"])
        self.assertEqual(t.status()["session"],"")
        await t.stop()
        for args in (("l16",False),("x",100),("l16",-2),("mp3",3001)):
            with self.assertRaises(ValueError):t.start(*args)
        for key in self.rooms:
            self.rooms[key].state="playing"
            with self.assertRaises(ValueError):t.start("l16",400)
            self.rooms[key].state="idle"
        self.assertFalse(t.folder.exists())

    def test_radio_only_needs_no_echo_but_still_checks_busy_renderer(self):
        del self.rooms["echo"]
        test = Companion(SimpleNamespace(rooms=self.rooms), LOCAL, self.test.folder,
                         renderer_entity=ENTITY, echo_enabled=False)
        with patch.object(test, "_begin") as begin:
            test.start("l16", 400)
            begin.assert_called_once_with("l16", 400)
            self.rooms["radio"].wanted = True
            with self.assertRaises(ValueError):
                test.start("l16", 400)
            begin.assert_called_once()

    def fake_session(self, base):
        """Exercise the real start checks and revision guards without discovery."""
        t=self.test
        async def hold(udn):
            await t.end.wait()
            t.relay=t.client=None
        with patch.object(t,"_run",hold):
            t.start("l16",base)
        self.addAsyncCleanup(t.stop)
        self.assertFalse(t.status()["adjustable"])
        t.client=SimpleNamespace(connected=True,is_time_synchronized=lambda: True)
        t.relay=SimpleNamespace(current=None,applied_trim_ms=0,set_trim=Mock())
        return t.status()

    def profile_session(self):
        self.fake_session(400)
        t=self.test
        t.client.identity=stored_identity(t.folder)
        return t

    def reboot(self):
        return Companion(self.test.runtime,LOCAL,self.test.folder)

    async def renderer(self):
        r=fixture.TestDlnaControl()
        await r.asyncSetUp()
        self.addAsyncCleanup(r.server.close)
        r.udn=f"<UDN>{renderer_id(ENTITY)}</UDN>"
        return r

    async def test_persist_only_current_applied_target_and_disable_preserves_defaults(self):
        t=self.profile_session()
        identity=t.client.identity.peer_id
        self.assertIsNone(t.status()["saved_ms"])
        self.assertFalse(t.direct)
        session=t.session
        t.tune(session,0,475)
        for args in ((session,1,475),(session,1,400),(session,0,475),("other",1,475),
                     (session,True,475),(session,1,475.),(session,1,475,1)):
            with self.assertRaises(ValueError):t.persist(*args)
        self.assertFalse((t.folder/"profile.json").exists())
        t.relay.applied_trim_ms=75
        with patch.object(t.client,"connected",False), self.assertRaises(ValueError):
            t.persist(session,1,475)
        t.persist(session,1,475,direct=True)
        s=t.status()
        self.assertTrue(s["persistent"] and s["direct"])
        self.assertEqual((s["saved_codec"],s["saved_ms"],s["base_ms"],s["seq"]),("l16",475,400,2))
        self.assertIsNone(s["remaining"])
        self.assertIn("DigitRadio",s["stage"])
        self.assertNotIn("gruppieren",s["stage"])
        for seq,direct in ((1,True),(2,False),(2,1)):
            with self.assertRaises(ValueError):t.persist(session,seq,475,direct)
        t.tune(session,2,490)
        self.assertEqual(self.reboot().delay_ms,475)
        t.relay.applied_trim_ms=90
        t.persist(session,3,490,True)
        self.assertEqual(self.reboot().delay_ms,490)
        await t.disable()
        self.assertFalse(t.active or t.direct or t.persistent)
        boot=self.reboot()
        boot.resume()
        self.assertFalse(boot.active or boot.direct or boot.persistent)
        self.assertEqual((boot.codec,boot.delay_ms,boot.status()["saved_ms"]),("l16",490,490))
        self.assertEqual(stored_identity(t.folder).peer_id, identity)

    async def test_profile_replace_failure_keeps_previous_profile_and_running_state(self):
        t=self.profile_session()
        t.persist(t.session,0,400)
        profile=t.folder/"profile.json"
        original=profile.read_bytes()
        self.assertEqual(profile.stat().st_mode & 0o777,0o600)
        t.tune(t.session,1,385)
        t.relay.applied_trim_ms=-15
        with patch("experimental.companion.os.replace",side_effect=OSError("disk")):
            with self.assertRaises(ValueError):t.persist(t.session,2,385)
            with self.assertRaises(ValueError):await t.disable()
        self.assertEqual((t.seq,t.status()["saved_ms"]),(2,400))
        self.assertTrue(t.persistent and t.active)
        self.assertEqual(profile.read_bytes(),original)
        self.assertEqual(set(p.name for p in t.folder.iterdir()),{"profile.json","player.key"})

    async def test_fail_closed_on_different_renderer_or_identity_and_unsafe_profiles(self):
        t=self.profile_session()
        t.persist(t.session,0,400,True)
        await t.stop()
        path=t.folder/"profile.json"
        data=json.loads(path.read_text())
        original=path.read_bytes()
        self.enterContext(self.assertLogs("bridge.sendspin",level="WARNING"))
        with patch.object(self.rooms["radio"],"entity",ENTITY[:-1]+"d"):
            self.assertFalse(self.reboot().persistent)
        for wrong in (dict(delay_ms=True),dict(delay_ms=3001),dict(enabled=1),dict(codec="other"),
                      dict(direct="true"),dict(renderer=ENTITY[:-1]+"d"),dict(foo=True)):
            path.write_text(json.dumps(dict(data,**wrong)))
            self.assertFalse(self.reboot().persistent)
        path.write_bytes(b"{")
        self.assertFalse(self.reboot().persistent)
        path.write_bytes(original)
        path.chmod(0o644)
        self.assertFalse(self.reboot().persistent)
        path.chmod(0o600)
        path.rename(t.folder/"other")
        path.symlink_to("other")
        self.assertFalse(self.reboot().persistent)
        path.unlink()
        (t.folder/"other").rename(path)
        key=t.folder/"player.key"
        key.unlink()
        self.assertFalse(self.reboot().persistent)
        self.assertFalse(key.exists())
        stored_identity(t.folder)
        self.assertFalse(self.reboot().persistent)

    async def test_absolute_targets_with_clipped_bounds_and_unique_sessions(self):
        t=self.test
        previous=None
        for base,lower,upper in ((400,100,700),(0,0,300),(2805,2505,3000),(3000,2700,3000)):
            s=self.fake_session(base)
            session=s["session"]
            self.assertRegex(session,r"^[a-f0-9]{32}$")
            self.assertTrue(s["adjustable"])
            self.assertIn("Gruppe",s["stage"])
            self.assertEqual((s["base_ms"],s["delay_ms"],s["applied_ms"]),(base,base,base))
            self.assertEqual((s["min_ms"],s["max_ms"],s["seq"]),(lower,upper,0))
            if previous:
                with self.assertRaises(ValueError):t.tune(previous,0,base)
            for value in (False,True,base+.0,lower-1,upper+1):
                with self.assertRaises(ValueError):t.tune(session,0,value)
            for seq in (False,0.,1,-1):
                with self.assertRaises(ValueError):t.tune(session,seq,base)
            t.relay.set_trim.assert_not_called()
            t.tune(session,0,upper)
            with self.assertRaises(ValueError):t.tune(session,0,lower)
            t.tune(session,1,lower)
            self.assertEqual(t.relay.set_trim.call_args_list,[call(upper-base),call(lower-base)])
            self.assertEqual((t.status()["seq"],t.status()["delay_ms"],t.status()["base_ms"]),
                             (2,lower,base))
            await t.stop()
            with self.assertRaises(ValueError):t.tune(session,2,base)
            previous=session
        self.assertFalse(t.folder.exists())

    async def test_in_flight_target_and_failed_tune_are_not_confused_with_applied_trim(self):
        t=self.test
        session=self.fake_session(400)["session"]
        t.relay.current=SimpleNamespace(ended=asyncio.Event(),first=False)
        t.tune(session,0,475)
        t.relay.applied_trim_ms=21
        t.relay.set_trim.side_effect=ValueError("Busy")
        with self.assertRaises(ValueError):t.tune(session,1,315)
        s=t.status()
        self.assertEqual((s["base_ms"],s["delay_ms"],s["applied_ms"],s["seq"]),(400,475,421,1))
        t.relay.set_trim.side_effect=None
        t.tune(session,1,315)
        t.relay.set_trim.assert_called_with(-85)
        self.assertEqual(t.status()["seq"],2)

    async def test_stop_disconnect_expiry_and_direct_airplay_block_tune_immediately(self):
        t=self.test
        session=self.fake_session(400)["session"]
        radio=self.rooms["radio"]
        def blocked():
            self.assertFalse(t.status()["adjustable"])
            with self.assertRaises(ValueError):t.tune(session,0,430)
            t.relay.set_trim.assert_not_called()
            self.assertEqual(t.status()["seq"],0)
        for owner,key,value in ((t.client,"connected",False),(radio,"wanted",True),
                                (radio,"closing",True),(radio.rx,"active",True),(t,"until",0)):
            with patch.object(owner,key,value):
                blocked()
        for signal in (t._lost,t.end):
            signal.set()
            blocked()
            signal.clear()
        radio.wanted=True
        await t.stop()
        radio.wanted=False
        self.assertIn("AirPlay",t.status()["stage"])

    def test_wire_lead_keeps_only_last_valid_measurement(self):
        relay=Relay(SimpleNamespace(is_time_synchronized=lambda: True),None,LOCAL,LOCAL)
        relay.playing=True
        relay.current=Mock()
        fmt=SimpleNamespace(codec=AudioCodec.PCM,pcm_format=SimpleNamespace(channels=2,sample_rate=48000,bit_depth=16))
        for us,expected in ((None,None),(0,None),(940_000,940),(965_600,966),
                            (0xFFFFFFFF,966),(0,966),(None,966)):
            relay._audio(0,b"",fmt,us)
            self.assertEqual(relay.stats.send_ahead_ms,expected)

    async def test_idle_tune_preserves_sdk_and_does_not_start_the_renderer(self):
        r=fixture.TestDlnaControl()
        await r.asyncSetUp()
        self.addAsyncCleanup(r.server.close)
        r.udn=f"<UDN>{renderer_id(ENTITY)}</UDN>"
        t=self.test
        async with Source() as src:
            with patch("experimental.companion.discover",return_value=r.url), patch("experimental.companion.LOCAL_SERVER",src.url):
                t.start("l16",420)
                try:
                    [(peer,role)]=await src._players(1)
                    client=t.client
                    self.assertEqual(t.status()["live_buffer_ms"],500)
                    self.assertEqual(role.get_min_buffer_us(),500_000)
                    self.assertEqual(role.get_required_lead_time_us(),1_600_000)
                    stream=peer.group.start_stream()
                    try:
                        await until(lambda:not peer.awaits_playback(role))
                        self.assertEqual(stream._min_send_ahead_us(),2_020_000)
                        stream.set_live_source(True)
                        self.assertEqual(stream._role_send_ahead_us(role,include_hold_back=False),920_000)
                        # The server also holds back one 25 ms PCM frame for live audio.
                        self.assertEqual(stream._min_send_ahead_us(),945_000)
                    finally:
                        await peer.group.stop()
                    t.tune(t.session,0,510)
                    self.assertEqual(t.status()["applied_ms"],510)
                    self.assertEqual(t.status()["delay_ms"],510)
                    self.assertIs(t.client,client)
                    self.assertTrue(peer.is_connected)
                    self.assertEqual(client.output_delay_ms,420)
                    self.assertEqual(role.get_output_delay_us(),420_000)
                    self.assertEqual(r.actions,["GetTransportInfo"])
                finally:
                    await t.stop()

    async def test_reject_occupied_dlna(self):
        r=fixture.TestDlnaControl()
        await r.asyncSetUp()
        self.addAsyncCleanup(r.server.close)
        r.udn=f"<UDN>{renderer_id(ENTITY)}</UDN>"
        r.state="PLAYING"
        with patch("experimental.companion.discover",return_value=r.url):
            self.test.start("l16",400)
            await self.test.task
        self.assertFalse(self.test.active)
        self.assertEqual(r.actions,["GetTransportInfo"])
        self.assertFalse(self.test.folder.exists())

    async def test_real_client_and_stop_on_direct_airplay(self):
        r=fixture.TestDlnaControl()
        await r.asyncSetUp()
        self.addAsyncCleanup(r.server.close)
        r.udn=f"<UDN>{renderer_id(ENTITY)}</UDN>"
        t=self.test
        leads=[]
        async def collect():
            async with asyncio.timeout(7), ClientSession() as http:
                while r.state!="PLAYING":await asyncio.sleep(.01)
                async with http.get(r.media) as res:
                    self.assertTrue(t.status()["synced"])
                    client=t.client
                    # Tune while the same HTTP stream is carrying PCM, then
                    # reverse the step so the clip retains its original length.
                    first=await res.content.readexactly(1920)
                    for seq,delay in enumerate((410,400)):
                        t.tune(t.session,seq,delay)
                        while t.status()["applied_ms"]!=delay:
                            await asyncio.sleep(.005)
                        self.assertEqual(client.output_delay_ms,400)
                        self.assertIs(client,t.client)
                    self.assertEqual(t.stats.trim_changes,2)
                    self.assertEqual(first+await res.read(),bytes(96000))
        async with Source() as src:
            with patch("experimental.companion.discover",return_value=r.url), patch("experimental.companion.LOCAL_SERVER",src.url):
                t.start("l16",400)
                with self.assertRaises(ValueError):t.start("mp3",0)
                try:
                    await until(lambda:t.client is not None)
                    t.client.add_audio_chunk_listener(lambda ts,data,fmt,us: leads.append(us))
                    await asyncio.gather(src.play(bytes(96000)),collect())
                    last=[us for us in leads if 0 < us < 0xFFFFFFFF][-1]
                    self.assertEqual(t.status()["stats"]["send_ahead_ms"],(last+500)//1000)
                    self.assertTrue(t.active)
                    self.assertEqual(t.stats.errors,0)
                    self.assertEqual(t.stats.started,1)
                    self.assertEqual(t.stats.late,0)
                    self.rooms["radio"].wanted=True
                    await asyncio.wait_for(t.task,2)
                    self.assertEqual(r.actions.count("Stop"),1)
                    self.assertFalse(t.active)
                    self.assertFalse(t.status()["synced"])
                    self.assertIn("AirPlay",t.status()["stage"])
                finally:
                    await t.stop()

    async def test_session_timeout_no_auto_resume(self):
        async def wait(*args):
            await asyncio.sleep(10)
        with patch("experimental.companion.SESSION_SECONDS",.05), patch("experimental.companion.discover",new=wait):
            self.test.start("mp3",0)
            await asyncio.wait_for(self.test.task,1)
        self.assertFalse(self.test.active)
        self.assertIn("Zeitlimit",self.test.status()["stage"])

    async def test_reboot_direct_retries_missing_and_busy_then_survives_server_and_dhcp_loss(self):
        t=self.profile_session()
        identity=t.client.identity.peer_id
        t.persist(t.session,0,400,True)
        await t.stop()
        # The production startup reads the profile before constructing rooms.
        runtime=SimpleNamespace(rooms={})
        boot=Companion(runtime,LOCAL,t.folder,renderer_entity=ENTITY)
        self.assertTrue(boot.direct and boot.persistent)
        self.assertFalse(boot.active)
        runtime.rooms=self.rooms
        radio=self.rooms["radio"]
        radio.renderer_entity=ENTITY
        radio.entity="media_player.virtual"
        radio.wanted=radio.rx.active=True
        self.rooms["echo"].state="playing"
        r,other=await self.renderer(),await self.renderer()
        r.state="PLAYING"
        addresses=[None,r.url]
        async def lookup(bind,udn):
            self.assertEqual(udn,renderer_id(ENTITY))
            if addresses[0] is None:
                addresses.pop(0)
                raise DlnaError("not found")
            return addresses[0]
        async with Source() as src:
            with (patch("experimental.companion.discover",new=lookup),
                  patch("experimental.companion.LOCAL_SERVER",src.url),
                  patch("experimental.companion.SESSION_SECONDS",.05),
                  patch("experimental.companion.RETRY_SECONDS",.02),
                  patch("experimental.companion.MAX_RETRY_SECONDS",.05),
                  patch("experimental.companion.HEALTH_SECONDS",.05)):
                boot.resume()
                worker=boot.task
                boot.resume()
                self.assertIs(boot.task,worker)
                try:
                    await until(lambda:len(r.actions)>=2)
                    self.assertEqual(set(r.actions),{"GetTransportInfo"})
                    self.assertFalse(boot.status()["adjustable"])
                    r.state="STOPPED"
                    await until(lambda:boot.status()["adjustable"])
                    self.assertNotEqual(t.session,boot.session)
                    session=boot.session
                    first=boot.client
                    self.assertEqual(first.identity.peer_id,identity)
                    await boot.yield_to_radio()
                    self.assertIs(boot.client,first)
                    boot.tune(session,boot.seq,450)
                    old_seq=boot.seq
                    await first.disconnect()
                    await until(lambda:boot.client is not first and boot.status()["adjustable"])
                    self.assertEqual((boot.session,boot.delay_ms),(session,400))
                    with self.assertRaises(ValueError):boot.tune(session,old_seq,460)
                    # The old endpoint now identifies a different renderer;
                    # no MA disconnect or playback request prompts this check.
                    second=boot.client
                    addresses[0]=other.url
                    r.udn="<UDN>uuid:other</UDN>"
                    await until(lambda:boot.client is not second and boot.status()["adjustable"])
                    self.assertEqual(boot.client.identity.peer_id,identity)
                    self.assertEqual(boot.session,session)
                    self.assertEqual(set(r.actions+other.actions),{"GetTransportInfo"})
                    self.assertIn("GetTransportInfo",other.actions)
                    self.assertFalse(boot.stream_owned)
                finally:
                    await boot.stop()
        self.assertTrue(boot.direct and boot.persistent)

    async def test_regular_airplay_suspends_then_persistent_reconnects_and_disables_offline(self):
        t=self.profile_session()
        t.persist(t.session,0,400)
        await t.stop()
        boot=self.reboot()
        radio=self.rooms["radio"]
        r=await self.renderer()
        async with Source() as src:
            with (patch("experimental.companion.discover",return_value=r.url),
                  patch("experimental.companion.LOCAL_SERVER",src.url),
                  patch("experimental.companion.RETRY_SECONDS",.02)):
                boot.resume()
                try:
                    await until(lambda:boot.status()["adjustable"])
                    session=boot.session
                    first=boot.client
                    radio.wanted=True
                    await asyncio.wait_for(boot.yield_to_radio(),2)
                    self.assertTrue(boot.active and boot.persistent)
                    self.assertIsNone(boot.client)
                    self.assertIn("AirPlay",boot.status()["stage"])
                    radio.wanted=False
                    await until(lambda:boot.status()["adjustable"])
                    self.assertIsNot(boot.client,first)
                    self.assertEqual(boot.session,session)
                    radio.rx.active=True
                    await boot.yield_to_radio()
                    self.assertFalse(boot.status()["adjustable"])
                    await boot.disable()
                    self.assertFalse(boot.active or self.reboot().persistent)
                    self.assertEqual(set(r.actions),{"GetTransportInfo"})
                finally:
                    await boot.stop()

    async def test_server_unavailable_keeps_disable_token_stable_and_does_not_play(self):
        t=self.profile_session()
        t.persist(t.session,0,400,True)
        await t.stop()
        r=await self.renderer()
        boot=self.reboot()
        # A local 404 models an unavailable MA socket. Never dial an external endpoint.
        bad=str(r.server.make_url("/no-sendspin").with_scheme("ws"))
        with (patch("experimental.companion.discover",return_value=r.url),
              patch("experimental.companion.LOCAL_SERVER",bad),
              patch("experimental.companion.RETRY_SECONDS",.02),
              patch("experimental.companion.MAX_RETRY_SECONDS",.04),
              self.assertLogs("bridge.sendspin",level="WARNING")):
            boot.resume()
            try:
                token=(boot.session,boot.seq)
                await until(lambda:len(r.actions)>=4)
                self.assertEqual((boot.session,boot.seq),token)
                self.assertFalse(boot.status()["adjustable"])
                self.assertEqual(set(r.actions),{"GetTransportInfo"})
                await boot.disable()
                self.assertFalse(self.reboot().persistent)
            finally:
                await boot.stop()

    async def test_enabling_during_play_keeps_same_stream_and_cancels_deadline(self):
        t=self.test
        r=await self.renderer()
        async def collect():
            async with asyncio.timeout(7), ClientSession() as http:
                await until(lambda:r.state=="PLAYING")
                async with http.get(r.media) as res:
                    first=await res.content.readexactly(1920)
                    await until(lambda:t.stream_owned)
                    client=t.client
                    t.persist(t.session,t.seq,400,True)
                    self.assertIsNone(t._deadline.when())
                    self.assertTrue(t.stream_owned and t.direct)
                    self.assertIs(client,t.client)
                    self.assertEqual(first+await res.read(),bytes(96000))
        async with Source() as src:
            with (patch("experimental.companion.discover",return_value=r.url),
                  patch("experimental.companion.LOCAL_SERVER",src.url)):
                t.start("l16",400)
                try:
                    await asyncio.gather(src.play(bytes(96000)),collect())
                    self.assertEqual(r.actions.count("Play"),1)
                    self.assertFalse(t.stream_owned)
                    self.assertTrue(t.persistent and t.active)
                finally:
                    await t.stop()
