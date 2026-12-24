"""Offline end-to-end calibration checks with the actual UI and Worklet.

Launch from the project directory with
python tests/browser/browsercheck.py --rate 48000 --report
python tests/browser/browsercheck.py --rate 48000 --report --diagnostic
python tests/browser/browsercheck.py --rate 48000 --report --music
python tests/browser/browsercheck.py --rate 48000 --wrong-mode
python tests/browser/browsercheck.py --listen
The only HTTP listener is ephemeral IPv4 loopback, with synthetic runtime data.
No user browser profile, audio output, microphone permission or actual API.
"""
import socket
from ipaddress import IPv4Address

LOOPBACK = str(IPv4Address(socket.INADDR_LOOPBACK))

import argparse
import asyncio
import hashlib
import json
import random
import re
import time
from pathlib import Path
from aiohttp import web
from playwright.async_api import async_playwright, expect

HERE = Path(__file__).resolve().parent
UI = HERE.parent.parent/"ui"
ASSETS = {"/"+p.name:p.read_bytes() for p in UI.iterdir() if p.suffix in (".html",".css",".js")}
MIME = {".html":"text/html", ".css":"text/css", ".js":"text/javascript"}
CSP = ("default-src 'self'; connect-src 'self'; media-src 'self' blob:; "
       "img-src 'self' data:; object-src 'none'; base-uri 'none'; frame-ancestors 'self'; "
       "form-action 'none'; worker-src 'self' blob:")

class Fake:
    def __init__(self, legacy, late, music, wrong_mode):
        self.music = music
        self.wrong_mode = wrong_mode
        self.late = late
        self.legacy = legacy
        self.revision = 0
        self.device = dict(id="echo", managed=True, name="Testlautsprecher", entity="media_player.a",
             latency_ms=100, online=True, ready=True, active=True, muted=False, probe_ms=0,
             instance="b"*32, session=17, generation=4, measurable=True, locked=True,
             clock_ready=True, error_ms=.125, buffered_ms=18.55, resyncs=0, trims=0,
             trimmed_ms=0, gaps=0, input_gaps=0, drops=0, adaptive=True,
             listen_reserve=320, listen_ms=0, listening=False)
        self.owner = self.expires = None
        self.audition = None
        self.listen_busy = False
        self.start = time.monotonic()
        self.writes, self.violations = [], []
        self.fast = 0
    def validate(self, path, body):
        d = self.device
        assert body["id"] == "echo"
        if not self.legacy:
            assert body["instance"] == d['instance'] and body["revision"] == self.revision
        if path == "/api/listen":
            assert set(body)=={"id","revision","session","instance","owner","delta_ms","release"}
            assert body["session"]==d["session"] and type(body["release"]) is bool
            owner,delta=body["owner"],body["delta_ms"]
            assert re.fullmatch("[a-f0-9]{32}",owner) and self.owner in (None,owner)
            assert type(delta) is int and delta%10==0 and -d["listen_reserve"]<=delta<=500
            if body["release"]:
                assert delta==0
                self.owner=None
            else:
                assert d["active"] and d["measurable"] and not d["muted"] and not d["probe_ms"]
                self.owner=owner
                self.audition=delta
            d.update(listen_ms=delta,listening=not body["release"])
        elif path == "/api/mute":
            assert body["session"] == d['session']
            mute, probe = body["muted"], body.get("probe_ms",0)
            assert type(mute) is bool and type(probe) is int
            assert probe in (0,450,420,480) and not (mute and probe)
            owner = body.get("owner","a"*32 if self.legacy else "")
            assert re.fullmatch("[a-f0-9]{32}", owner)
            assert self.owner in (None, owner)
            if mute: assert not d["muted"] and not d["probe_ms"]
            if probe: assert d["muted"] and self.owner == owner
            self.owner = owner if (mute or probe) else None
            self.expires = time.monotonic()+10 if self.owner else None
            d.update(muted=mute, probe_ms=probe)
        elif path == "/api/report":
            assert not self.owner
            assert set(body)=={"id","instance","revision","session","rounds","result","mode"}
            assert body["mode"]==("music" if self.music else "tone")
            coarse = abs(self.late)>320
            assert body["session"]==d["session"]
            probes=[r["probe_ms"] for r in body["rounds"]]
            if self.wrong_mode:
                assert body["result"]=="failed" and probes and probes==[450,480,420][:len(probes)]
            else:
                assert body["result"]==("music" if self.music else "wide" if coarse else "ok")
                assert probes==[450,480,420]
            for r in body["rounds"]:
                levels={"ref_db","pair_db"}
                assert not levels.intersection(r) or levels.issubset(r)
                for k in levels.intersection(r):
                    assert type(r[k]) is int and -120<=r[k]<=0
                fields=set(r)-levels
                if self.wrong_mode:
                    assert fields=={"code","probe_ms"} and r["code"]=="reference"
                    continue
                if self.music:
                    assert fields=={"code","probe_ms","lag_ms"} and r["code"]=="music"
                    assert type(r["lag_ms"]) is int and 80<=r["lag_ms"]<=900
                    assert r["lag_ms"]==abs(self.late+r["probe_ms"])
                    continue
                assert fields=={"code","probe_ms","ms","pairs","attempts","shift_ms"}
                assert r["code"]==("coarse" if coarse else "ok")
                assert (3 if coarse else 2) <= r["pairs"] <= r["attempts"] <= 4
                assert type(r["ms"]) is int and r["ms"]==self.late
        elif path == "/api/update":
            assert not d["active"] and not self.owner
            assert self.revision==body["revision"]==0 and type(body["latency_ms"]) is int
            if not self.legacy:
                assert body["session"]==d["session"]
                if self.audition is not None:
                    assert set(body)=={"id","revision","session","instance","entity","previous_ms","latency_ms","audition"}
                    assert body["audition"] is True and body["latency_ms"]==d["latency_ms"]+self.audition
                else:
                    assert body["calibration"] is True and "name" not in body
                assert body["entity"]==d["entity"] and body["previous_ms"]==d["latency_ms"]
            self.revision+=1
            d.update(instance="c"*32, latency_ms=body["latency_ms"],session=0,generation=0)
        else:
            raise AssertionError(path)
    async def serve(self, request):
        path = request.path
        if self.expires and self.expires<=time.monotonic():
            self.owner=self.expires=None
            self.device.update(muted=False,probe_ms=0)
        if path == "/": path="/index.html"
        if path in ASSETS and request.method=="GET":
            return web.Response(body=ASSETS[path],content_type=MIME[Path(path).suffix],
                    headers={"Content-Security-Policy":CSP,"Permissions-Policy":"microphone=(), camera=()",
                             "X-Content-Type-Options":"nosniff","Cache-Control":"no-store"})
        if request.method=="GET" and path in ("/api/status","/api/measurement_status"):
            status=dict(version="2.6.0",revision=self.revision, devices=[self.device])
            if path=="/api/status":
                status.update(settings=dict(adaptive_timing=True, buffer_correction=True,
                    buffer_diagnostics=False),players=[],catalog_ready=True,busy=False)
            else:
                self.fast+=1
            return web.json_response(status)
        if request.method=="POST":
            body = await request.json()
            self.writes.append((round(time.monotonic()-self.start,2),path,body))
            try:
                assert request.headers.get("X-Bridge")=="1"
                if path=="/api/listen":
                    # Keep the first response pending across rapid clicks.
                    assert not self.listen_busy, "overlapping listen requests"
                    self.listen_busy=True
                    try:
                        await asyncio.sleep(.12)
                        self.validate(path,body)
                        return web.json_response({"ok":True,"delta_ms":body["delta_ms"]})
                    finally:
                        self.listen_busy=False
                self.validate(path,body)
            except Exception as e:
                self.violations.append([path,body,repr(e)])
                return web.json_response({"error":"Rejected by offline fixture"},status=409)
            return web.json_response({"ok":True,"revision":self.revision})
        raise web.HTTPNotFound()

async def check_listen(page, fake, snap, report):
    """Run the actual dialog against an isolated, delayed preview endpoint."""
    tablet=report["name"]=="tablet"
    d=fake.device
    opener=page.locator('button[data-action="listen"]').first
    dlg=page.locator("dialog[open]")
    def button(label):
        return dlg.get_by_role("button",name=label,exact=True)
    earlier,later=button("10 ms früher"),button("10 ms später")
    save=dlg.get_by_role("button",name=re.compile("ms übernehmen",re.I))
    async def press(control):
        if tablet:
            await control.tap()
        else:
            await control.click()
    async def settled(delta, released=False):
        limit=time.monotonic()+5
        while fake.listen_busy or d["listen_ms"]!=delta or d["listening"]==released:
            assert time.monotonic()<limit and not fake.violations,(delta,released,fake.writes)
            await asyncio.sleep(.02)
        assert not fake.revision and d["latency_ms"]==100
        assert all(p=="/api/listen" for _,p,_ in fake.writes)

    await press(opener)
    await expect(dlg).to_contain_text("Live-Abgleich")
    await snap("initial")
    report["buttons"]=[]
    for control in (earlier,later):
        await expect(control).to_be_in_viewport(ratio=1)
        rect=await control.bounding_box()
        assert min(rect["width"],rect["height"])>=44,rect
        report["buttons"].append(rect)
    await press(earlier)
    await settled(-10)
    await page.keyboard.press("ArrowLeft")
    await settled(-20)
    await page.keyboard.press("ArrowRight")
    await settled(-10)
    await press(button("Zurücksetzen"))
    await settled(0)
    # Multiple physical clicks within one response time must retain the full delta.
    await later.click(click_count=4)
    await settled(40)
    await expect(dlg.locator("#listen-value")).to_have_text("+140 ms")
    await snap("active")
    assert not await save.is_visible() or not await save.is_enabled()
    await page.keyboard.press("Escape")
    await dlg.wait_for(state="hidden")
    await settled(0,released=True)
    assert fake.writes[-1][2]["release"] and len({b["owner"] for _,_,b in fake.writes})==1

    # Clamp the displayed target and network request at both ends of the range.
    await press(opener)
    bound,control=(-320,earlier) if tablet else (500,later)
    await control.click(click_count=abs(bound)//10+1)
    await settled(bound)
    await expect(control).to_be_disabled()
    await expect(dlg.locator("#listen-state")).to_have_text("Live · Vorschau")
    # Close while an adjustment is in flight. Its delayed response must not
    # reinstate the preview after release.
    await press(later if tablet else earlier)
    await press(button("Schließen"))
    await dlg.wait_for(state="hidden")
    await settled(0,released=True)
    assert fake.writes[-1][2]["release"]

    # A lease expiring during playback cancels the offer, even after stopping.
    await press(opener)
    await press(earlier)
    await settled(-10)
    await expect(dlg.locator("#listen-state")).to_have_text("Live · Vorschau")
    fake.owner=None
    d.update(listen_ms=0,listening=False)
    await expect(dlg.get_by_role("alert")).to_contain_text("Vorschau beendet")
    await expect(dlg.locator("#listen-value")).to_have_text("+100 ms")
    await expect(dlg.locator("#listen-state")).to_have_text("Ausgangswert")
    await snap("expired")
    d.update(active=False,measurable=False)
    await expect(dlg.locator("#listen-state")).to_have_text("Warte auf AirPlay")
    assert not await save.is_visible() and not await dlg.get_by_role("alert").is_visible()
    await snap("expired-idle")
    async with page.expect_response(lambda r:r.url.endswith("/api/listen")):
        await press(button("Schließen"))
    await dlg.wait_for(state="hidden")
    assert fake.writes[-1][2]["release"]
    d.update(active=True,measurable=True,session=d["session"]+1)
    await page.reload()

    # End playback in the fixture. The app must wait for explicit acceptance.
    await press(opener)
    delta=20 if tablet else -20
    for i in (1,2):
        await press(later if tablet else earlier)
        await settled(i*delta//2)
    fake.owner=None
    d.update(active=False,measurable=False,locked=False,clock_ready=False,
             generation=5,listen_ms=0,listening=False)
    await expect(save).to_be_enabled(timeout=12000)
    await expect(save).to_contain_text(f"{100+delta} ms")
    await snap("idle")
    assert not fake.revision and d["latency_ms"]==100
    await press(save)
    await page.wait_for_function("() => !document.querySelector('dialog[open]')")
    assert fake.revision==1 and d["latency_ms"]==100+delta
    assert [p for _,p,_ in fake.writes if p!="/api/listen"]==["/api/update"]
    assert await page.evaluate("window.__probe.calls===0")
    await snap("verified")
    print(report["name"],"listen OK, saved on idle",d["latency_ms"],"ms",flush=True)

async def exercise(browser, name, size, late, options):
    fake=Fake(options.legacy, late, options.music, options.wrong_mode)
    music_input=options.music or options.wrong_mode
    diagnostic=music_input or options.diagnostic
    app=web.Application(client_max_size=4096)
    app.router.add_route("*","/{path:.*}",fake.serve)
    runner=web.AppRunner(app,access_log=None)
    await runner.setup()
    await web.TCPSite(runner,LOOPBACK,0).start()
    url=f"http://{LOOPBACK}:"+str(runner.addresses[0][1])+"/"
    ctx=await browser.new_context(viewport={"width":size[0],"height":size[1]},
          has_touch=name=="tablet",is_mobile=name=="tablet",locale="de-DE",permissions=[],
          service_workers="block")
    async def restrict(route):
        if route.request.url.startswith(url):
            await route.continue_()
        else:
            fake.violations.append(["unexpected request",route.request.url])
            await route.abort()
    await ctx.route("**/*",restrict)
    page=await ctx.new_page()
    page.set_default_timeout(6000)
    errors=[]
    page.on("pageerror",lambda e: errors.append(str(e)))
    page.on("console",lambda e: errors.append(e.text) if e.type=="error" else None)
    scene={"sampleRate":options.rate,"music":music_input,"late":late,"offset":round(random.Random(options.seed+late).uniform(.05,14.95),6)}
    music=(HERE/"music.js").read_text() if music_input else ""
    await page.add_init_script(script="window.scenario="+json.dumps(scene)+";\n"+music+(HERE/"synthetic.js").read_text())
    report=dict(name=name,viewport=size,scene=scene,chrome=browser.version,errors=errors,
         writes=fake.writes,violations=fake.violations,
         assets={k:hashlib.sha256(v).hexdigest() for k,v in ASSETS.items()})
    basename = name + (str(options.rate) if options.rate else "") + ("-wrong-mode" if options.wrong_mode else "-music" if options.music else "-diagnostic" if options.diagnostic else "")
    if options.listen:
        basename=name+"-listen"
    async def snap(label):
        await page.screenshot(path=HERE/(basename+"-"+label+".png"))
        overflow=await page.evaluate("""() => {
            const nodes=[document.documentElement, document.querySelector("dialog[open]"),
                         document.querySelector("dialog[open] .sheet")];
            return nodes.flatMap(n=>n && n.scrollWidth > n.clientWidth+1 ? [[n.scrollWidth,n.clientWidth]]:[]);
        }""")
        assert not overflow,overflow
    try:
        await page.goto(url)
        if options.listen:
            await check_listen(page,fake,snap,report)
            assert not errors and not fake.violations,(errors,fake.violations)
            report["pass"]=True
            return True
        await page.locator('[data-action="meter"]').first.click()
        dlg=page.locator("dialog[open]")
        if not music_input:
            summary=dlg.locator("summary").first
            await summary.click()
            await page.wait_for_function("() => window.__probe.wavBytes > 0")
            await summary.click()
        start=dlg.get_by_role("button",name="Musik prüfen" if options.music else "Testton messen",exact=True)
        await snap("initial")
        abort=dlg.get_by_role("button",name="Abbrechen")
        await start.click()
        await page.wait_for_function("() => window.__probe.settings.some(([muted])=>muted) && window.__probe.blocks>4")
        await snap("active")
        await abort.click()
        await page.wait_for_function("() => window.__health().closed && window.__health().tracks.every(t=>t==='ended')")
        await start.wait_for()
        assert not fake.owner and fake.revision==0 and fake.device["muted"]==False
        report["cancelled"]=await page.evaluate("window.__health()")
        assert report["cancelled"]["fallback"]==0 and report["cancelled"]["worklets"]==1
        print(name,"cancel OK",scene,flush=True)
        if not options.quick:
            n=len(fake.writes)
            await start.click()
            await abort.wait_for(state="visible")
            await abort.wait_for(state="hidden",timeout=125000)
            await snap("proposal")
            report["proposal"]=await dlg.inner_text()
            report["health"]=await page.evaluate("window.__health()")
            health=report["health"]
            assert health["tracks"]==["ended"] and health["closed"]
            assert health["worklets"]==2 and health["fallback"]==0
            assert health["blocks"]>(60 if options.wrong_mode else 350)
            assert not fake.owner and not fake.revision and fake.device["latency_ms"]==100
            if not options.wrong_mode:
                assert {b["probe_ms"] for t,p,b in fake.writes[n:] if p=="/api/mute" and b.get("probe_ms")}=={450,420,480}
                assert options.legacy or fake.fast>6
            assert all(p=="/api/mute" for t,p,b in fake.writes)
            save=dlg.get_by_role("button",name=re.compile("übernehmen",re.I))
            if diagnostic:
                assert not await save.is_visible()
                assert not await page.evaluate("Object.keys(sessionStorage).some(k => k.startsWith('airplay.meter.'))")
                message = await dlg.locator(".notice").first.inner_text()
                if music_input:
                    assert not health.get("wavBytes") and health["music"]["rms"]>.10
                if options.wrong_mode:
                    # Check the explanation itself, not the always-visible action label.
                    explanation=await dlg.get_by_role("alert").inner_text()
                    assert "Musik prüfen" in explanation, explanation
                    assert "zu leise" not in report["proposal"].casefold()
                    assert await dlg.get_by_role("button",name="Musik prüfen",exact=True).is_enabled()
                elif options.music:
                    assert f"{abs(late)} ms" in message, message
                    assert ("früh" if late<0 else "spät") in message, message
                elif late:
                    assert "Diagnose · +850 ms" in message and "850 ms zu spät" in message, message
                else:
                    assert "0 ms. Keine Anpassung" in message, message
            else:
                assert await dlg.get_by_role("button",name="Testton erneut messen",exact=True).is_visible()
                shown=await save.inner_text()
                assert str(100-late)+" ms" in shown, (shown,report["proposal"])
                if await save.is_enabled():
                    await save.click()
                    await dlg.get_by_role("alert").wait_for()
                    assert fake.revision==0 and all(p=="/api/mute" for t,p,b in fake.writes)
            if options.report:
                report_button=dlg.get_by_role("button",name="Messbericht im App-Protokoll speichern")
                assert await report_button.is_visible()
                await report_button.click()
                await dlg.get_by_text("Messbericht im Protokoll der Bridge gespeichert.",exact=True).wait_for()
                expected=[b for t,p,b in fake.writes if p=="/api/report"]
                assert len(expected)==1
                if not music_input:
                    assert all(r["ms"]==late for r in expected[0]["rounds"])
                assert fake.revision==0 and not fake.owner
                await snap("report")
            if diagnostic:
                assert fake.revision==0 and fake.device["latency_ms"]==100
                assert all(p!="/api/update" for t,p,b in fake.writes)
                print(name,"mode mismatch OK" if options.wrong_mode else f"diagnostic OK, no change {late} ms",flush=True)
            else:
                fake.device.update(active=False, measurable=False, locked=False, clock_ready=False,generation=5)
                await save.click()
                await dlg.get_by_role("button",name="Testton erneut messen",exact=True).wait_for()
                await snap("verified")
                assert fake.revision==1 and fake.device["latency_ms"]==100-late
                assert sum(p=="/api/update" for t,p,b in fake.writes)==1
                print(name,"proposal and idle save OK",shown,health["blocks"],"blocks",flush=True)
        assert not errors and not fake.violations,(errors,fake.violations)
        report["pass"]=True
    except Exception as exc:
        report["failure"]=repr(exc)
        report["body"]=await page.locator("body").inner_text()
        report["health"]=await page.evaluate("window.__health?.()")
        await page.screenshot(path=HERE/(basename+"-failed.png"))
        print(name, "FAIL", report["failure"],report["body"][-700:],report["health"],errors,fake.violations,flush=True)
    finally:
        report["fast"]=fake.fast
        (HERE/(basename+".json")).write_text(json.dumps(report,indent=2,ensure_ascii=False))
        await ctx.close()
        await runner.cleanup()
    return report.get("pass",False)

async def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--legacy",action="store_true")
    parser.add_argument("--quick",action="store_true")
    parser.add_argument("--seed",type=int,default=82831)
    parser.add_argument("--report",action="store_true")
    parser.add_argument("--rate",type=int)
    modes=parser.add_mutually_exclusive_group()
    modes.add_argument("--listen",action="store_true",help="Exercise touch and keyboard timing previews, release and idle confirmation")
    modes.add_argument("--wrong-mode",action="store_true",help="Choose test tone measurement while music plays")
    modes.add_argument("--music",action="store_true",help="Measure original synthetic music, with no test tone or change")
    modes.add_argument("--diagnostic",action="store_true",help="Measure 0 and +850 ms with no correction allowed")
    opts=parser.parse_args()
    offsets=(-250,40) if opts.music or opts.wrong_mode else (0,850) if opts.diagnostic else (27,-33)
    async with async_playwright() as pw:
        browser=await pw.chromium.launch(channel="chrome", headless=True,args=[
           "--mute-audio", "--disable-background-networking", "--disable-component-update",
           "--disable-sync", "--use-fake-device-for-media-stream", "--disable-default-apps",
           "--no-proxy-server",f"--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE {LOOPBACK}"])
        try:
            ok=await asyncio.gather(exercise(browser,"desktop",(1440,900),offsets[0],opts),
                                    exercise(browser,"tablet",(820,1180),offsets[1],opts))
        finally:
            await browser.close()
        if not all(ok): raise SystemExit(1)

if __name__=="__main__":
    asyncio.run(main())
