/* node --test tests/test_meter.js. All signals are synthetic. */
"use strict";
const {test} = require("node:test");
const assert = require("node:assert/strict");
const {sweep, wav, analyse, delay, recommendation, recordedLevel, RECORD} = require("../ui/meter.js");

function at(t) {
  const second = Math.floor(t);
  return t - second - [0,0,.020,.080,.160,.060,.200,.180,.120,0,.120,.220,.180,.100,.140][((second % 15)+15)%15];
}

function capture({start, target = 0, rate = 48000, gain = 0, noise = .001, drift = 0, phase = 0}) {
  const count = Math.round(RECORD * rate);
  const samples = new Float32Array(count);
  const frame = Math.round(start * rate);
  let seed = 59;
  for (let n = 0; n < count; n++) {
    seed = (1664525 * seed + 1013904223) >>> 0;
    const t = (frame+n) / rate * (1+drift) - .127;
    const ref = .035*sweep(at(t)) + .009*sweep(at(t-.014));
    const other = .035*gain*sweep(at(t-target/1000), phase);
    samples[n] = ref + other + noise*(seed / 0x100000000 - .5);
  }
  return analyse({samples, rate, frame});
}

test("WAV preserves every sweep, marks every fourth with a down-chirp and repeats every minute", async () => {
  const file = wav();
  const data = new DataView(await file.arrayBuffer());
  assert.equal(data.getUint32(24, true), 24000);
  assert.equal(data.getUint16(22, true), 1);
  assert.equal(data.getUint32(40, true), 180*24000*2);
  assert.equal(data.byteLength, 44 + 180*24000*2);
  const rate = 24000, period = 60*rate;
  for (let i=0; i<period; i++) {
    const sample = data.getInt16(44 + 2*i, true);
    assert.equal(sample, data.getInt16(44 + 2*(period+i), true));
    assert.equal(sample, data.getInt16(44 + 2*(2*period+i), true));
    const t = at(i/rate), u = t-.040;
    if (Math.floor(i/rate)%4 === 0 && u>=0 && u<.084) {
      // Independent reference: the mean frequency through time u of a
      // linear descent from 530 to 260 Hz determines accumulated phase.
      const cycles = u*(530-135*u/.084);
      const edge = Math.min(1, u/.004, (.084-u)/.004);
      const fade = Math.sin(Math.PI*edge/2)**2;
      assert.ok(Math.abs(sample - 4400*fade*Math.sin(2*Math.PI*cycles)) <= 1);
    } else {
      assert.ok(Math.abs(sample - 5100*sweep(t)) <= 1);
    }
  }
});
for (const rate of [44100,48000]) {
  const options = {rate, drift: 0.00006};
  const reference = capture({...options, start:1.003});
  for (const target of [-135,-30,-7,0,9,38,127]) {
    test(rate + " Hz, target " + target + " ms with clock drift, reflection and noise", () => {
      const both = capture({...options, start:7.516, target, gain:.72, phase:.35});
      const result = delay(reference, both);
      assert.ok(Math.abs(result-target)<1, String(result));
    });
  }
}
test("Reject a reference heard twice and an offset beyond the fine adjustment range", () => {
  const reference = capture({start:0});
  assert.throws(() => delay(reference, capture({start:6})));
  for (const target of [280, -850, 1020, -1800, 1990]) {
    assert.throws(() => delay(reference, capture({start:6, target, gain:.7})));
  }
});
test("Reject silence, clipping and inconsistent repetitions", () => {
  const samples = new Float32Array(48000 * RECORD);
  assert.throws(() => analyse({samples, rate:48000, frame:0}));
  samples.fill(1);
  assert.throws(() => analyse({samples, rate:48000, frame:0}));
  assert.throws(() => recommendation([2,4,14], 100));
  assert.throws(() => recommendation([12,-3], 100));
  assert.throws(() => recommendation([4,6,NaN], 100));
  assert.throws(() => recommendation([4,4,4], -1900));
});
test("A late speaker gets an earlier play time, an early speaker a later one", () => {
  assert.deepEqual(recommendation([28,30,31],100), {late:30, value:70});
  assert.deepEqual(recommendation([-34,-30,-32],-850), {late:-32, value:-818});
});
test("Original microphone RMS is independent of test tone detection", () => {
  const samples = Float32Array.from({length:24000},(_,i) => .1*Math.sin(2*Math.PI*1000*i/24000));
  assert.equal(recordedLevel(samples),-23);
  assert.equal(recordedLevel(samples.fill(.5)),-6);
  assert.equal(recordedLevel(samples.fill(0)),-120);
  assert.equal(recordedLevel(samples.fill(1)),0);
  samples[12] = NaN;
  assert.throws(() => recordedLevel(samples), /unterbrochen/);
});

const vm = require("node:vm");
const fs = require("node:fs");
const code = fs.readFileSync(require.resolve("../ui/meter.js"), "utf8");

function harness(mode) {
  class Element extends EventTarget {
    constructor(tag) { super(); this.tag = tag; this.children = []; this.paused = true; }
    append(n) { this.children.push(n); }
    setAttribute() {}
    showModal() { this.open = true; }
    close() { this.open = false; this.onclose?.(); }
    pause() { this.paused = true; }
    remove() {}
    click() { if (!this.disabled && !this.hidden) this.dispatchEvent(new Event("click")); }
  }
  const doc = new EventTarget();
  doc.currentScript = {src: "./meter.js"};
  doc.body = new Element("body");
  const elements = [];
  doc.createElement = tag => {
    const node = new Element(tag);
    elements.push(node);
    return node;
  };
  const button = pattern => elements.find(el => el.tag === "button" && pattern.test(el.textContent));
  const stats = {stops:0, closed:0, permissions:0};
  const calls = [];
  const d = {name:"Test", id:"test", entity:"media_player.a", instance:"a".repeat(32), latency_ms:100, active:true, ready:true, session:2,
    adaptive:true, locked:true, revision:0, muted:false, probe_ms:0, resyncs:0,
    clock_ready:true, generation:0, trims:0, input_gaps:0, gaps:0, drops:0};
  let timer, frame = 0;
  const rate = 24000;
  // Repeatable broadband excitation, indexable before and after the probe.
  function noise(n) {
    let x = Math.imul(n^(n>>>16), 0x7feb352d);
    x = Math.imul(x^(x>>>15), 0x846ca68b);
    return (x^(x>>>16))/2147483648;
  }
  class AudioNode {
    connect(node) { return node; }
    disconnect() {}
  }
  class Context {
    constructor() { this.sampleRate = rate; this.state = "running"; this.destination = {}; }
    createMediaStreamSource() { return new AudioNode(); }
    createGain() { const n = new AudioNode(); n.gain = {value:1}; return n; }
    createScriptProcessor() {
      const n = new AudioNode();
      const deliver = () => {
        if (this.state === "closed") return;
        const samples = new Float32Array(2048);
        for (let i=0; i<samples.length; i++) {
          const t = (frame+i)/rate;
          if (mode==="silence" || (mode==="silentPair" && !d.muted)) continue;
          if (mode==="sine") {
            samples[i]=(d.muted ? .1 : .2)*Math.sin(2*Math.PI*t*1000);
            continue;
          }
          if (mode==="broadband") {
            samples[i]=.08*noise(frame+i)+(d.muted ? 0 : .065*noise(frame+i-(d.probe_ms-23)*24));
            continue;
          }
          const absent = mode === "noTarget" || (mode === "badFirst" && calls.length === 2);
          const delta = mode === "cancelOffset" ? -.450 : mode === "inSync" ? 0 : mode === "wide" ? -.251 : mode==="small" ? (d.session===2 ? .009 : .011) : mode==="varying" ? (d.session===2 ? .012 : -.011) : .03;
          samples[i] = ((mode === "noMac" || (mode === "weakFirst" && calls.length === 1)) ? 0 : .05 * sweep(at(t))) + ((d.muted || absent) ? 0 : .04*sweep(at(t-delta-d.probe_ms/1000)));
        }
        n.onaudioprocess?.({playbackTime:frame/rate, inputBuffer:{getChannelData:()=>samples}});
        frame += 2048;
        timer = setImmediate(deliver);
      };
      timer = setImmediate(deliver);
      return n;
    }
    resume() { return Promise.resolve(); }
    close() { stats.closed++; clearImmediate(timer); this.state = "closed"; return Promise.resolve(); }
  }
  const navigator = {mediaDevices:{async getUserMedia() {
    stats.permissions++;
    if (mode === "denied") throw Object.assign(Error(), {name:"NotAllowedError"});
    return {getTracks:() => [{stop:()=>stats.stops++}], getAudioTracks:() => [{label:"iPad-Testeingang"}]};
  }}};
  const window = new EventTarget();
  window.AudioContext = Context;
  window.isSecureContext = true;
  vm.runInNewContext(code, {window, navigator, document:doc, crypto:require("node:crypto").webcrypto, AbortController, setTimeout:(fn,ms) =>
    setTimeout(fn,ms===3800 || ms===750 ? 0 : ms), clearTimeout});
  let polls = 0;
  async function api(path, body) {
    if (path === "api/measurement_status" && mode === "startup") {
      d.locked = ++polls >= 3;
      d.clock_ready = d.locked;
      d.measurable = polls >= 2;
    }
    if (path === "api/status" || path === "api/measurement_status") return {devices:[{...d}], revision:d.revision};
    calls.push({path, ...body});
    if (path === "api/mute") {
      if (mode === "competing") throw Error("Eine weitere Messung läuft bereits.");
      d.muted = body.muted;
      if (mode === "inputGaps" && d.probe_ms === 0 && body.probe_ms) d.input_gaps++;
      if (mode === "restart" && d.muted) d.instance = "f".repeat(32);
      d.probe_ms = body.probe_ms;
      if (mode === "slewing" && d.muted) { d.locked = false; d.error_ms = 5.2; }
      if (mode === "jump" && d.muted && calls.length === 1) d.resyncs++;
      if (mode === "gaps" && d.probe_ms) d.gaps++;
      if (mode === "pause" && d.probe_ms && calls.length === 2) d.generation++;
      if (mode === "cancelPair" && d.probe_ms) button(/Abbrechen/).click();
      if (mode === "cancel" && d.muted) button(/Abbrechen/).click();
      if (mode === "session" && d.muted) d.session++;
    } else if (path === "api/report") {
      return {ok:true};
    } else if (path === "api/update") {
      d.latency_ms = body.latency_ms;
      d.revision = "saved";
    } else throw Error("Unexpected request");
  }
  window.openMeter({...d}, api, async () => {});
  async function until(fn) {
    const start = Date.now();
    while (!fn()) {
      if (Date.now() - start > 15000) throw Error("Timed out");
      await new Promise(resolve => setImmediate(resolve));
    }
  }
  return {button, until, device:d, stats, calls, elements};
}
test("Waits for the stream and lock in the same session", async () => {
  const {button, until, calls, stats} = harness("startup");
  button(/Testton messen/).click();
  await until(() => stats.closed);
  assert.equal(calls.length, 9);
  assert.ok(calls.every(c => c.session === 2));
  assert.ok(button(/70 ms übernehmen/));
});
for (const mode of ["slewing", "jump", "pause"]) {
  test("Finishes with valid pairs through " + mode, async () => {
    const {button, until, device, calls, stats} = harness(mode);
    button(/Testton messen/).click();
    await until(() => stats.closed);
    assert.equal(calls.filter(c=>c.muted).length, mode === "slewing" ? 3 : 4);
    assert.equal(device.probe_ms,0);
    assert.equal(device.muted,false);
    assert.ok(button(/70 ms übernehmen/));
    assert.equal(device.latency_ms,100);
  });
}
for (const mode of ["gaps","inputGaps","cancelPair"]) {
  test("Restores normal output without proposing changes for " + mode, async () => {
    const {button, until, device, stats, elements} = harness(mode);
    button(/Testton messen/).click();
    await until(() => stats.closed && !device.probe_ms);
    assert.equal(device.muted,false);
    assert.equal(device.latency_ms,100);
    assert.equal(button(/übernehmen/),undefined);
    if (mode === "gaps" || mode === "inputGaps") assert.ok(elements.some(el => /Mehrere Zeitsprünge/.test(el.textContent)));
  });
}
test("Retries only an unusable first comparison, without uploading input labels", async () => {
  const {button, until, device, calls, stats, elements} = harness("badFirst");
  button(/Testton messen/).click();
  await until(() => stats.closed);
  assert.deepEqual(calls.map(c=>c.probe_ms).filter(Boolean), [450,480,420,450]);
  assert.ok(elements.some(el => el.textContent?.includes("iPad-Testeingang")));
  assert.ok(!JSON.stringify(calls).includes("iPad-Testeingang"));
  assert.ok(button(/70 ms übernehmen/));
  assert.equal(device.probe_ms,0);
  assert.equal(device.latency_ms,100);
});
test("Missing target across all phases never yields a correction", async () => {
  const {button, until, device, calls, stats, elements} = harness("noTarget");
  button(/Testton messen/).click();
  await until(() => stats.closed);
  assert.deepEqual(calls.map(c=>c.probe_ms).filter(Boolean), [450,480,420]);
  assert.ok(elements.some(el => el.textContent?.includes("0 von 3 Runden")));
  assert.equal(button(/übernehmen/),undefined);
  assert.equal(device.probe_ms,0);
  assert.equal(device.latency_ms,100);
});
for (const [mode,expected,outcome] of [
  ["cancelOffset",/0 von 3 Runden auswertbar/,"failed"],
  ["inSync",/Keine Anpassung empfohlen/,"ok"],
  ["wide",/Diagnose.*-251 ms.*Kein Wert wurde geändert/,"wide"]
]) {
  test("Distinguish overlapping pulses, synchronized playback and diagnostic offsets: " + mode, async () => {
    const {button, until, device, calls, stats, elements} = harness(mode);
    button(/Testton messen/).click();
    await until(() => stats.closed);
    assert.ok(elements.some(el => expected.test(el.textContent)));
    assert.equal(button(/übernehmen/),undefined);
    button(/Messbericht im App-Protokoll speichern/).click();
    await until(()=>calls.at(-1).path==="api/report");
    const report = calls.at(-1);
    assert.equal(report.result,outcome);
    assert.equal(report.rounds[0].probe_ms,450);
    // At -450 ms the first probe overlaps exactly and no independent
    // second speaker can be established. This is not a zero-offset result.
    if (mode === "cancelOffset") assert.equal(report.rounds[0].code,"target");
    else assert.ok(report.rounds.every(r => r.code === "ok" && r.ms === (mode === "wide" ? -251 : 0)));
    assert.equal(calls.filter(c=>c.path==="api/update").length,0);
    assert.equal(device.latency_ms,100);
    assert.equal(device.probe_ms,0);
  });
}
test("Missing MacBook tone is explained and mute is released", async () => {
  const {button, until, elements, calls, stats, device} = harness("noMac");
  button(/Testton messen/).click();
  await until(() => stats.closed && !device.muted);
  assert.ok(elements.some(el => /hört das MacBook/.test(el.textContent)));
  assert.deepEqual(calls.map(c=>c.muted), [true,false,false,true,false,false]);
  assert.equal(device.latency_ms,100);
});
test("Offline player without stream never opens the mic", async () => {
  const {button, until, elements, calls, stats, device} = harness();
  device.measurable = device.online = false;
  button(/Testton messen/).click();
  await until(() => stats.closed);
  assert.ok(elements.some(el => /Music Assistant nicht erreichbar/.test(el.textContent)));
  assert.equal(calls.length + stats.permissions,0);
});
test("Capture, suggest only, require idle before save and allow a check", async () => {
  const {button, until, device, stats, calls} = harness();
  button(/Testton messen/).click();
  await until(() => stats.closed);
  assert.equal(stats.stops,1);
  assert.deepEqual(calls.map(c=>c.muted), [true,false,false,true,false,false,true,false,false]);
  assert.deepEqual(calls.map(c=>c.probe_ms), [0,450,0,0,480,0,0,420,0]);
  assert.equal(device.latency_ms,100);
  const apply = button(/70 ms übernehmen/);
  assert.ok(apply);
  apply.click();
  await until(()=>!apply.disabled);
  assert.equal(calls.length, 9);
  device.active = false;
  apply.click();
  await until(()=>!apply.disabled);
  assert.equal(device.latency_ms,70);
  const update = calls.at(-1);
  assert.equal(update.previous_ms,100);
  assert.equal(update.entity, "media_player.a");
  assert.equal(update.calibration,true);
  assert.equal(update.instance,device.instance);
  assert.equal(update.name,undefined);
  assert.ok(button(/Testton erneut messen/));
});
for (const mode of ["cancel", "session", "denied", "idle"]) {
  test(mode + " stops capture and leaves the speaker unmuted", async () => {
    const {button, until, device, stats, calls} = harness(mode);
    if (mode === "idle") device.active = false;
    button(/Testton messen/).click();
    await until(()=>stats.closed && !device.muted);
    assert.equal(device.latency_ms,100);
    assert.equal(stats.permissions, mode === "idle" ? 0 : 1);
    assert.equal(stats.stops, mode === "denied" || mode === "idle" ? 0 : 1);
    if (mode === "cancel" || mode === "session") assert.deepEqual(calls.map(c=>c.muted), [true,false]);
    else assert.equal(calls.length,0);
  });
}
test("A single weak MacBook reference is retried once with the same probe", async () => {
  const {button, until, device, calls, stats} = harness("weakFirst");
  button(/Testton messen/).click();
  await until(() => stats.closed);
  assert.deepEqual(calls.map(c => c.probe_ms).filter(Boolean),[450,480,420,450]);
  assert.ok(button(/70 ms übernehmen/));
  assert.equal(device.latency_ms,100);
  assert.equal(new Set(calls.map(c=>c.owner)).size,1);
  assert.match(calls[0].owner,/^[a-f0-9]{32}$/);
  assert.ok(calls.every(c => c.instance === device.instance && c.revision === 0));
});
test("A competing browser never releases another browser's gate", async () => {
  const {button, until, device, calls, stats} = harness("competing");
  button(/Testton messen/).click();
  await until(() => stats.closed);
  assert.deepEqual(calls.map(c => c.muted), [true]);
  assert.equal(button(/übernehmen/),undefined);
  assert.equal(device.latency_ms,100);
});
test("Reused session after receiver restart invalidates the run", async () => {
  const {button, until, device, calls, stats} = harness("restart");
  button(/Testton messen/).click();
  await until(() => stats.closed && !device.muted);
  assert.deepEqual(calls.map(c=>c.muted), [true,false]);
  assert.equal(button(/übernehmen/),undefined);
  assert.equal(device.latency_ms,100);
});
test("Numeric reports are opt-in, with neither audio nor device labels", async () => {
  const {button, until, device, calls, stats} = harness("badFirst");
  button(/Testton messen/).click();
  await until(() => stats.closed);
  assert.ok(calls.every(c=>c.path==="api/mute"));
  button(/Messbericht im App-Protokoll speichern/).click();
  await until(()=>calls.at(-1).path==="api/report");
  const report = calls.at(-1);
  assert.deepEqual(Object.keys(report).sort(),["id","instance","mode","path","result","revision","rounds","session"]);
  assert.equal(report.mode,"tone");
  assert.equal(report.result,"ok");
  assert.equal(report.rounds.length,4);
  assert.equal(report.rounds[0].code,"target");
  assert.equal(report.rounds.at(-1).ms,30);
  for (const row of report.rounds) {
    assert.ok(Number.isInteger(row.ref_db) && row.ref_db>-60 && row.ref_db<-20);
    assert.ok(Number.isInteger(row.pair_db) && row.pair_db>-60 && row.pair_db<-20);
    if (row.code==="ok") {
      assert.deepEqual(Object.keys(row).sort(),["attempts","code","ms","pair_db","pairs","probe_ms","ref_db","shift_ms"]);
    } else {
      assert.deepEqual(Object.keys(row).sort(),["code","pair_db","peaks_ms","probe_ms","ref_db","shift_ms"]);
      assert.ok(row.peaks_ms.length<=4 && row.peaks_ms.every(Number.isInteger));
    }
  }
  assert.ok(!JSON.stringify(report).includes("iPad-Testeingang"));
  assert.equal(device.latency_ms,100);
});

for (const [mode,reason,code,refDb,pairDb] of [
  ["sine",/Kein eindeutiger Testton.*Spotify.*Musik prüfen/,"reference",-23,-17],
  ["silence",/Kaum Mikrofonsignal.*Eingang am iPad/,"weak",-120,-120],
  ["silentPair",/zweiten Aufnahme.*verstummt/,"weak",null,-120],
]) {
  test("Test tone mode distinguishes invalid waveform from missing microphone audio — "+mode, async () => {
    const {button,until,device,calls,stats,elements}=harness(mode);
    button(/Testton messen/).click();
    await until(()=>stats.closed && !device.probe_ms);
    assert.ok(elements.some(el=>reason.test(el.textContent)));
    assert.ok(elements.some(el=>!el.hidden && /Mikrofonpegel \(RMS\).*dBFS.*dBFS/.test(el.textContent)));
    assert.equal(button(/übernehmen/),undefined);
    assert.ok(calls.every(c=>c.path==="api/mute"));
    button(/Messbericht im App-Protokoll speichern/).click();
    await until(()=>calls.at(-1).path==="api/report");
    const report=calls.at(-1);
    assert.equal(report.mode,"tone");
    assert.equal(report.result,"failed");
    assert.equal(report.rounds.length,2);
    for (const row of report.rounds) {
      assert.deepEqual(Object.keys(row).sort(),["code","pair_db","probe_ms","ref_db"]);
      assert.equal(row.code,code);
      if (refDb===null) assert.ok(row.ref_db>-60);
      else assert.equal(row.ref_db,refDb);
      assert.equal(row.pair_db,pairDb);
    }
    assert.equal(device.muted,false);
    assert.equal(device.latency_ms,100);
    assert.ok(!JSON.stringify(report).includes("iPad-Testeingang"));
  });
}

test("Music diagnosis after a wrong tone selection resets the report and never offers to save a delay", async () => {
  const {button,until,device,calls,stats,elements}=harness("broadband");
  button(/Testton messen/).click();
  await until(()=>stats.closed===1);
  assert.ok(elements.some(el=>/Kein eindeutiger Testton/.test(el.textContent)));
  button(/Musik prüfen/).click();
  await until(()=>stats.closed===2);
  assert.ok(elements.some(el=>/Musik.*-23 ms.*zu früh.*Nur Diagnose/.test(el.textContent)));
  assert.equal(button(/übernehmen/),undefined);
  assert.ok(calls.every(c=>c.path==="api/mute"));
  button(/Messbericht im App-Protokoll speichern/).click();
  await until(()=>calls.at(-1).path==="api/report");
  const report=calls.at(-1);
  assert.equal(report.mode,"music");
  assert.equal(report.result,"music");
  assert.equal(report.rounds.length,3);
  for (const row of report.rounds) {
    assert.deepEqual(Object.keys(row).sort(),["code","lag_ms","pair_db","probe_ms","ref_db"]);
    assert.equal(row.code,"music");
    assert.equal(row.lag_ms,row.probe_ms-23);
    assert.ok(Number.isInteger(row.ref_db) && Number.isInteger(row.pair_db));
  }
  assert.ok(!JSON.stringify(report).includes("iPad-Testeingang"));
  assert.equal(device.latency_ms,100);
});
test("A new AirPlay session invalidates a successful but unsaved proposal", async () => {
  const {button, until, device, calls, stats} = harness();
  button(/Testton messen/).click();
  await until(() => stats.closed);
  const apply = button(/70 ms übernehmen/);
  assert.ok(apply);
  device.active = false;
  device.session++;
  apply.click();
  await until(() => !apply.disabled);
  assert.equal(apply.hidden,true);
  assert.equal(device.latency_ms,100);
  assert.ok(calls.every(c => c.path !== "api/update"));
});

test("A 4–15 ms correction requires a matching independent AirPlay start", async () => {
  const {button,until,device,stats,calls,elements}=harness("small");
  for(let n=1;n<=2;n++){
    button(/Testton messen/).click();
    await until(()=>stats.closed===n);
    assert.ok(elements.some(el=>/Kleine Abweichung/.test(el.textContent)));
    assert.equal(button(/übernehmen/),undefined);
  }
  device.session++;
  button(/Testton messen/).click();
  await until(()=>stats.closed===3);
  assert.ok(button(/90 ms übernehmen/)); // each connection has equal weight
  assert.ok(calls.every(c=>c.path==="api/mute"));
});

test("Opposing residuals on two starts do not lead to an offset change", async () => {
  const {button,until,device,stats,calls,elements}=harness("varying");
  button(/Testton messen/).click();
  await until(()=>stats.closed===1);
  device.session++;
  button(/Testton messen/).click();
  await until(()=>stats.closed===2);
  assert.ok(elements.some(el=>/stimmen nicht sicher/.test(el.textContent)));
  assert.equal(button(/übernehmen/),undefined);
  assert.ok(calls.every(c=>c.path==="api/mute"));
});

test("Session repeatability check rejects noise, sign flips and excessive spread", () => {
  const {repeatCheck}=require("../ui/meter.js");
  const check=(...values)=>repeatCheck(values.map((late,session)=>({late,session})));
  for (const sign of [-1,1]) {
    for(let i=4;i<=15;i++){
      assert.equal(check(sign*i),null);
      assert.equal(check(sign*i,sign*i),sign*i);
      assert.equal(check(sign*i,-sign*i),null);
    }
    assert.equal(check(sign*16),sign*16);
    assert.equal(check(sign*4,sign*3),null);
    assert.equal(check(sign*29,sign*34),null);
    assert.equal(check(sign*29,sign*33),sign*31);
    assert.equal(check(sign*181),null);
  }
});
