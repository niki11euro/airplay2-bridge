"""Profile commands never change the normal AirPlay settings or start audio."""
import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock

from panel import Panel, Problem, SENDSPIN_ENTITY


class ProfileApi(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.c = SimpleNamespace(active=True, persistent=False, direct=False,
            stream_owned=False, persist=Mock(), disable=AsyncMock(), stop=AsyncMock(),
            session="a"*32, seq=4, status=Mock(return_value={"delay_ms":420}))
        self.room = SimpleNamespace(closing=False, wanted=False, rx=SimpleNamespace(active=False),
            target=SimpleNamespace(grouped=False), switching=False, refresh_route=Mock())
        self.runtime = SimpleNamespace(rooms={"radio":self.room}, lock=asyncio.Lock(),
            home=SimpleNamespace(is_radio_player=AsyncMock(return_value=True),call=AsyncMock()),
            companion=self.c, commit=AsyncMock())
        self.panel = Panel(self.runtime, SimpleNamespace(revision=17, devices={}, settings={}))
        self.save = dict(action="persist",revision=17,session=self.c.session,seq=4,
                         delay_ms=420,direct=True)
        self.off = dict(action="disable",revision=17,session=self.c.session,seq=4)

    def tearDown(self):
        self.assertEqual(self.panel.store.revision,17)
        self.runtime.commit.assert_not_awaited()
        self.runtime.home.call.assert_not_awaited()
        self.assertFalse(self.room.switching)

    async def test_persist_sets_route_once_without_starting_media(self):
        result = await self.panel.command("sendspin",self.save)
        self.assertTrue(result["ok"])
        self.runtime.home.is_radio_player.assert_awaited_once()
        self.c.persist.assert_called_once_with(self.c.session,4,420,direct=True)
        self.room.refresh_route.assert_called_once()

    async def test_persist_normal_active_tuning_does_not_change_route(self):
        self.room.wanted = self.room.rx.active = True
        self.c.persistent = self.c.direct = True
        self.assertTrue((await self.panel.command("sendspin",self.save))["ok"])
        self.runtime.home.is_radio_player.assert_not_awaited()
        self.room.refresh_route.assert_not_called()

    async def test_reject_stale_malformed_or_ambiguous_commands(self):
        bad = [{k:v for k,v in self.save.items() if k != field} for field in self.save]
        bad += [dict(self.save, **delta) for delta in [
            {"revision":16}, {"session":""}, {"session":"b"*32}, {"seq":3}, {"seq":4.0},
            {"delay_ms":False}, {"delay_ms":-1}, {"delay_ms":3001}, {"direct":1},
            {"action":"disable"}, {"codec":"mp3"}]]
        for data in bad:
            with self.subTest(data=data), self.assertRaises(Problem):
                await self.panel.command("sendspin",data)
        self.c.persist.assert_not_called()
        self.c.disable.assert_not_awaited()

    async def test_switch_refuses_grouped_unverified_and_racing_airplay(self):
        self.room.target.grouped = True
        with self.assertRaises(Problem):
            await self.panel.command("sendspin",self.save)
        self.room.target.grouped = False
        self.runtime.home.is_radio_player.return_value = False
        with self.assertRaises(Problem):
            await self.panel.command("sendspin",self.save)
        async def racing():
            self.room.wanted = True
            return True
        self.runtime.home.is_radio_player.side_effect = racing
        with self.assertRaises(Problem):
            await self.panel.command("sendspin",self.save)
        self.c.persist.assert_not_called()

    async def test_old_stop_cannot_kill_saved_profile_and_disable_is_scoped(self):
        self.c.persistent = self.c.direct = True
        for invalid in [{"action":"stop"},dict(self.off,seq=2),dict(self.off,session="old")]:
            with self.assertRaises(Problem):
                await self.panel.command("sendspin",invalid)
        self.room.rx.active = True
        with self.assertRaises(Problem):
            await self.panel.command("sendspin",self.off)
        self.c.stop.assert_not_awaited()
        self.c.disable.assert_not_awaited()
        self.room.rx.active = False
        self.assertTrue((await self.panel.command("sendspin",self.off))["ok"])
        self.c.disable.assert_awaited_once()
        self.room.refresh_route.assert_called_once()

    async def test_failed_write_clears_the_switch_guard(self):
        self.c.persist.side_effect = ValueError("Speichern fehlgeschlagen")
        with self.assertRaises(Problem):
            await self.panel.command("sendspin",self.save)
        self.assertFalse(self.c.direct)
        self.assertFalse(self.room.switching)

    async def test_only_active_echo_and_radio_pair_gets_group_guidance(self):
        self.panel.catalog = AsyncMock(return_value=[])
        self.runtime.rooms["echo"] = SimpleNamespace(entity="media_player.echo")
        pair = ["media_player.echo", SENDSPIN_ENTITY]
        for active, members, expected in [
                (True, pair, True), (True, pair[::-1], True), (False, pair, False),
                (True, None, False), (True, [SENDSPIN_ENTITY], False),
                (True, pair + ["media_player.extra"], False)]:
            self.room.target.attrs = dict(group_members=members)
            self.c.status.return_value = dict(active=active)
            self.assertIs((await self.panel.status())["sendspin"]["paired"], expected)

    async def test_reserved_virtual_player_cannot_be_added_twice(self):
        self.panel.catalog = AsyncMock(return_value=[dict(name="Test",entity=SENDSPIN_ENTITY)])
        self.assertEqual((await self.panel.status())["players"], [])
        with self.assertRaises(Problem):
            await self.panel.command("add",dict(entity=SENDSPIN_ENTITY,revision=17))
