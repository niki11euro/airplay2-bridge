"""Offline DOM and timing check. Supply the existing three-minute bridge WAV.
The browser reads six windows of the input file. No sound device is used.
"""
import socket
from ipaddress import IPv4Address

LOOPBACK = str(IPv4Address(socket.INADDR_LOOPBACK))

import asyncio, sys, wave
from pathlib import Path
from aiohttp import web
from playwright.async_api import async_playwright
from browsercheck import Fake, ASSETS, MIME, CSP

# Emulate iPad microphone sample indices from the existing reference track.
# Only the stream clock and the position in that track change per station.
INIT = """
const nativeTimer = window.setTimeout.bind(window);
const starts = [2300, 16370, 25190, 47230, 56410, 73820];
const shifts = [0, 37, 487, -14, 436, 0];
let sink, pcm, index=0, stopped=0;
window.testState=()=>[index,stopped];
window.setTimeout=(fn,ms,...a)=>{
  if(ms!==1800) return nativeTimer(fn,ms,...a);
  return nativeTimer(()=>{
    fn(...a);
    nativeTimer(()=>{
      if (!sink) return;
      const frame=starts[index]*24, read=frame-shifts[index]*24;
      index++;
      for(let j=0;j<5.4*24000;j+=2048) {
        const part = Float32Array.from(pcm.subarray(read+j, read+j+2048),x=>x/32768);
        sink.onaudioprocess({playbackTime:(frame+j)/24000,inputBuffer:{getChannelData:()=>part}});
      }
    },5);
  },12);
};
class Node {connect(d){return d;} disconnect(){}}
class Context extends EventTarget {
  constructor(){super(); this.sampleRate=24000; this.state='running';}
  async resume() {}
  createMediaStreamSource(){return new Node();}
  createGain(){return Object.assign(new Node(), {gain:{value:0}});}
  createScriptProcessor(){sink=new Node();return sink;}
  async close(){this.state='closed';sink=null;}
}
window.AudioContext=Context;
const track=Object.assign(new EventTarget(),{stop(){stopped++;}});
Object.defineProperty(navigator,'mediaDevices',{value:{getUserMedia:async()=>{
  pcm = new Int16Array(await (await fetch('/known.pcm')).arrayBuffer());
  return {getTracks:()=>[track],getAudioTracks:()=>[track]};
}}});
"""

async def main():
    with wave.open(sys.argv[1]) as f:
        assert (f.getframerate(),f.getsampwidth(),f.getnchannels())==(24000,2,1)
        pcm=f.readframes(81*24000)
    fixture=Fake(False,0,False,False).device
    devices=[dict(fixture,latency_ms=-250,volume_pct=48),dict(fixture,id="radio",name="DigitRadio",
        latency_ms=-150,volume_pct=54,instance="c"*32,entity="media_player.radio",
        output_entity="media_player.sendspin")]
    owners, writes={},[]
    async def serve(req):
        path=req.path
        if path=="/": path="/index.html"
        if path in ASSETS:
            return web.Response(body=ASSETS[path],content_type=MIME[Path(path).suffix],
                headers={"Content-Security-Policy":CSP,"Permissions-Policy":"microphone=(), camera=()"})
        if path=="/known.pcm": return web.Response(body=pcm)
        if path in ("/api/status","/api/measurement_status"):
            return web.json_response(dict(version="2.6.0",revision=22,devices=devices,settings={},players=[]))
        assert req.method=="POST" and path=="/api/mute"
        data=await req.json()
        d=next(x for x in devices if x["id"]==data["id"])
        key=d["id"]
        assert data["instance"]==d["instance"] and data["session"]==17
        assert data["owner"]==owners.get(key,data["owner"])
        if data["muted"]: owners[key]=data["owner"]
        elif data["probe_ms"]: assert d["muted"] and data["probe_ms"]==450
        else: owners.pop(key,None)
        d.update(muted=data["muted"],probe_ms=data["probe_ms"])
        writes.append((key,data["muted"],data["probe_ms"]))
        return web.json_response({"ok":True})
    app=web.Application()
    app.router.add_route("*","/{path:.*}",serve)
    runner=web.AppRunner(app,access_log=None)
    await runner.setup()
    await web.TCPSite(runner,LOOPBACK,0).start()
    url=f"http://{LOOPBACK}:"+str(runner.addresses[0][1])+"/"
    try:
        async with async_playwright() as pw:
            browser=await pw.chromium.launch(channel="chrome",headless=True,args=["--mute-audio","--disable-background-networking","--disable-sync","--no-proxy-server"])
            page=await browser.new_page(viewport={"width":820,"height":1180},has_touch=True,is_mobile=True,permissions=[])
            page.set_default_timeout(5000)
            errors=[]
            page.on("pageerror",lambda e: errors.append(str(e)))
            await page.route("**/*",lambda r:r.continue_() if r.request.url.startswith(url) else r.abort())
            await page.add_init_script(script=INIT)
            await page.goto(url)
            await page.locator("#walk-open").click()
            dlg=page.locator(".walk-dialog")
            try:
                async def check_fit():
                    for w in (320,390,768,820,1024,1440):
                        await page.set_viewport_size({"width":w,"height":820})
                        assert await page.evaluate("""() => [document.documentElement, document.querySelector('.walk-dialog'), document.querySelector('.walk-dialog .sheet')].every(e=>e.scrollWidth<=e.clientWidth+1)"""),w
                await check_fit()
                assert await page.locator(".route-info").all_text_contents()==["Einzeln wählbar · Lautstärke 48 %","Einzeln wählbar · Sendspin → DLNA · Lautstärke 54 %"]
                await dlg.get_by_text("Rundgang starten",exact=True).click()
                for name in ("MacBook","Testlautsprecher","DigitRadio","MacBook"):
                    await dlg.locator(".walk-progress h2").get_by_text(name,exact=True).wait_for()
                    await dlg.get_by_text("Hier messen",exact=True).click()
                result=dlg.locator(".walk-result")
                await result.wait_for(state="visible")
                await check_fit()
                txt=await result.inner_text()
                assert "37 ms später" in txt and "-287 ms" in txt and "14 ms früher" in txt and "-136 ms" in txt,txt
                assert not owners and not errors and await page.evaluate("testState()")==[6,1],(owners,errors)
                assert [v[0] for v in writes if v[2]]==["echo","radio"]
                await dlg.get_by_text("Zurück zur Vorbereitung",exact=True).click()
                await dlg.get_by_text("Rundgang starten",exact=True).click()
                await dlg.get_by_text("Hier messen",exact=True).wait_for()
                await page.evaluate("window.dispatchEvent(new Event('pagehide'))")
                await dlg.get_by_text("Messung beendet. Kein Wert geändert.",exact=True).wait_for()
                assert not owners and not errors and await page.evaluate("testState()")==[6,2]
                print("OK: six widths, four positions, six captures, +37 and -14 ms, two individual volumes, ownership, abort on pagehide, microphone released")
            except Exception:
                print(errors,await dlg.inner_text(),writes)
                raise
            finally: await browser.close()
    finally: await runner.cleanup()

if __name__=="__main__": asyncio.run(main())
