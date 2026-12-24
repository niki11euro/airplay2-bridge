"""Frame-level invariants independent of networking and wall-clock timing."""
from directnetwork import LOOPBACK
from random import Random
from struct import pack, unpack_from
import unittest

from .audio import LiveTap
from .relay import Relay

T0 = 2 ** 53 + 19
PCM = Random(486).randbytes(192000 * 4)


class TestLiveTap(unittest.TestCase):
    def test_exact_early_late_and_reset_for_many_reversals(self):
        tap = LiveTap(T0, 0)
        self.assertTrue(tap.append(T0, PCM))
        rng = Random(395)
        schedule = ([0]*63 + [1, 5, 10, -1, -10, -5, -300, 300, 0] +
                    [rng.randint(-300,300) for i in range(250)] + [0])
        last = 0
        for n, trim in enumerate(schedule):
            stamp, buf = tap.render(trim)
            first = (10*n + trim) * 192
            self.assertEqual(len(buf),1920)
            self.assertEqual(stamp,T0 + n*10000)
            self.assertEqual(tap.applied,trim)
            self.assertEqual(buf[191*4:],PCM[first+191*4:first+1920])
            old = (10*n + last)*192
            self.assertEqual(buf[:4],PCM[old:old+4])
            self.assertEqual(tap.end*4-tap.begin*4,len(tap.pcm))
            last = trim
        self.assertEqual(tap.applied,0)

    def test_initial_trim_moves_deadline_once_preserving_all_pcm(self):
        for trim in (-300,-5,0,1,10,300):
            tap = LiveTap(T0,trim)
            n = 0
            blocks = []
            for amount in (25,18,3,111,8,521,673):
                self.assertTrue(tap.append(T0+n*1000, PCM[n*192:(n+amount)*192]))
                n += amount
                while tap.source < tap.end:
                    cursor = tap.source
                    stamp, buf = tap.render(trim)
                    self.assertEqual(stamp, T0 + cursor*1000000//48000 - trim*1000)
                    blocks.append(buf)
            self.assertEqual(b"".join(blocks),PCM[:n*192])
            self.assertLessEqual(len(tap.pcm),600*192)

    def test_defer_when_history_or_future_is_missing(self):
        tap = LiveTap(T0,0)
        self.assertTrue(tap.append(T0,PCM[:10*192]))
        self.assertTrue(tap.needs_more(10))
        self.assertEqual(tap.render(10)[1],PCM[:10*192])
        self.assertEqual(tap.applied,0)
        self.assertTrue(tap.append(T0+10_000,PCM[10*192:70*192]))
        self.assertEqual(tap.render(-15)[1],PCM[10*192:20*192])
        self.assertEqual(tap.applied,0)
        buf=tap.render(-15)[1]
        self.assertEqual(tap.applied,-15)
        self.assertEqual(buf[192*4:],PCM[192*9:192*15])
        self.assertFalse(tap.append(T0+72_001,bytes(4)))
        self.assertFalse(tap.append(T0-200_000,bytes(4)))
        self.assertEqual(tap.end,70*48)

    def test_fade_endpoints_and_safe_stereo_full_scale(self):
        pos,neg=pack('<hh',32767,-32768),pack('<hh',-32768,32767)
        tap = LiveTap(T0,0)
        tap.append(T0,pos*480+neg*480)
        _,buf=tap.render(10)
        values=[unpack_from('<hh',buf,i*4) for i in range(480)]
        self.assertEqual(values[0],(32767,-32768))
        self.assertEqual(buf[191*4:],neg*(480-191))
        self.assertTrue(all(x[0]>=y[0] and x[1]<=y[1] for x,y in zip(values,values[1:])))

    def test_invalid_trim_ignored_and_clear_drops_only_audio(self):
        relay=Relay(None,None,LOOPBACK,LOOPBACK)
        relay.set_trim(17)
        for v in (301,-301,True,0.5,"10",None):
            with self.assertRaises(ValueError):
                relay.set_trim(v)
        relay._end()
        self.assertEqual(relay.applied_trim_ms,17)


class TestStalls(unittest.IsolatedAsyncioTestCase):
    async def simulate(self, lag, lead=483, first_late=0):
        """Virtual clock stalls after one good packet, then continues normally."""
        from types import SimpleNamespace
        from .relay import Output
        clock = SimpleNamespace(now=first_late,output_delay_ms=lead,
                                now_us=lambda:clock.now,compute_play_time=lambda ts:ts,
                                is_time_synchronized=lambda:True)
        relay = Relay(clock,None,LOOPBACK,LOOPBACK)
        out = Output(relay)
        received=[]
        async def wait(stamp,ahead=0):
            if stamp >= 150000:
                return None
            if stamp >= 10000:
                clock.now=max(clock.now,10000+lag)
            clock.now=max(clock.now,stamp-ahead)
            return clock.now-stamp
        async def drain():
            pass
        out._wait = wait
        output=SimpleNamespace(write=received.append,is_closing=lambda:False,drain=drain)
        out.feed(0, PCM[:160*192])
        await out.pump(output)
        return relay.stats,b"".join(received)

    async def test_short_stalls_preserve_pcm_and_do_not_retime(self):
        ref, expected = await self.simulate(0)
        self.assertEqual(ref.sent,15)
        self.assertEqual(ref.recovered,0)
        for stall in (26000,55000,64000,99000,100000):
            stats, actual = await self.simulate(stall)
            self.assertEqual(actual,expected)
            self.assertEqual(stats.late,0)
            self.assertEqual(stats.worst_dispatch_us,stall)
            self.assertEqual(stats.recovered,(stall-25001)//10000+1)

    async def test_do_not_catch_up_after_exhausting_reserve_or_on_start(self):
        for lag,lead,initial in ((100001,483,0),(51000,100,0),(28000,0,0),(0,483,60000)):
            stats, pcm=await self.simulate(lag,lead,initial)
            self.assertEqual(stats.recovered,0)
            self.assertGreater(stats.late,0)
            self.assertEqual(stats.sent+stats.late,15)
            self.assertEqual(len(pcm),stats.sent*1920)
