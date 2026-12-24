"""Supervisor command gating. No HA requests or real players."""
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock
from panel import Panel, Problem


class TrialApi(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.test=SimpleNamespace(active=False,start=Mock(),stop=AsyncMock(),tune=Mock(),status=Mock())
        self.runtime=SimpleNamespace(companion=self.test,commit=AsyncMock())
        self.panel=Panel(self.runtime,SimpleNamespace(revision=7))
        self.start=dict(action="start",codec="l16",delay_ms=400,revision=7)
        self.tune=dict(action="tune",revision=7,session="a"*32,seq=0,delay_ms=415)

    async def test_only_explicit_current_revision_can_arm(self):
        for args in (dict(self.start,revision=8),dict(self.start,action="oops"),{"action":"start"}):
            with self.assertRaises(Problem):await self.panel.command("sendspin",args)
        self.test.start.assert_not_called()
        self.assertTrue((await self.panel.command("sendspin",self.start))["ok"])
        self.test.start.assert_called_once_with("l16",400)
        self.runtime.commit.assert_not_awaited()

    async def test_no_delay_or_flag_edits_during_trial(self):
        self.test.active=True
        for action,args in [("update",dict(id="radio",latency_ms=0)),("update",dict(id="echo",latency_ms=0)),
                              ("settings",dict(adaptive_timing=False))]:
            with self.assertRaises(Problem):await self.panel.command(action,args)
        self.runtime.commit.assert_not_awaited()

    async def test_tune_returns_fresh_status_without_start_stop_or_commit(self):
        self.test.active=True
        snapshot=dict(active=True,session=self.tune["session"],seq=1,delay_ms=415,applied_ms=400)
        self.test.status.side_effect=lambda: snapshot if self.test.tune.called else None
        self.assertEqual(await self.panel.command("sendspin",self.tune),dict(ok=True,sendspin=snapshot))
        self.test.tune.assert_called_once_with(self.tune["session"],0,415)
        self.test.start.assert_not_called()
        self.test.stop.assert_not_awaited()
        self.runtime.commit.assert_not_awaited()
        self.assertEqual(self.panel.store.revision,7)

    async def test_tune_only_accepts_current_revision_and_exact_fields(self):
        self.test.active=True
        for key in self.tune:
            with self.subTest(missing=key), self.assertRaises(Problem):
                await self.panel.command("sendspin",{k:v for k,v in self.tune.items() if k!=key})
        for args in (dict(revision=6),dict(revision=7.),dict(session=False),dict(session=""),
                     dict(seq=-1),dict(seq=False),dict(seq=0.),dict(delay_ms=True),
                     dict(delay_ms=400.),dict(delay_ms=-1),dict(delay_ms=3001),
                     dict(delay_ms="400"),dict(codec="l16"),dict(save=True)):
            with self.subTest(changes=args), self.assertRaises(Problem):
                await self.panel.command("sendspin",dict(self.tune,**args))
        self.panel.store.revision=1
        with self.assertRaises(Problem):
            await self.panel.command("sendspin",dict(self.tune,revision=True))
        self.test.tune.assert_not_called()
        self.runtime.commit.assert_not_awaited()

    async def test_tune_rejected_on_stale_session_or_during_other_changes(self):
        self.test.active=True
        async with self.panel.lock:
            with self.assertRaises(Problem):
                await self.panel.command("sendspin",self.tune)
        self.panel.closing=True
        with self.assertRaises(Problem):
            await self.panel.command("sendspin",self.tune)
        self.test.tune.assert_not_called()
        self.panel.closing=False
        self.test.tune.side_effect=ValueError("Stale session")
        with self.assertRaises(Problem) as exc:
            await self.panel.command("sendspin",self.tune)
        self.assertEqual(exc.exception.status,409)
        self.test.status.assert_not_called()
        self.runtime.commit.assert_not_awaited()

    async def test_stop_even_with_stale_revision_and_pending_edit(self):
        self.test.active=True
        async with self.panel.lock:
            await self.panel.command("sendspin",dict(action="stop",revision=0))
        self.test.stop.assert_awaited_once()
        self.runtime.commit.assert_not_awaited()
