/* No DOM, microphone or network. Gates model panel.measurement_gate. */
"use strict";
const {test} = require("node:test");
const assert = require("node:assert/strict");
const WalkSession = require("../ui/walk-session.js");

function fixture(t, count = 2) {
  const timer = setTimeout;
  const ctrl = new AbortController();
  const state = {revision:8, devices:Array.from({length:count}, (_, i) => ({
    id:"speaker" + i, name:"Box " + i, instance:String(i).repeat(32), entity:"media_player.box_" + i,
    session:7 + i, generation:2, adaptive:true, clock_ready:true, locked:true,
    active:true, ready:true, online:true, measurable:true, latency_ms:i ? -850 : 100,
    muted:false, probe_ms:0, resyncs:0, trims:0, drops:0, input_gaps:0, gaps:0,
    volume_pct:45, route_stamp:null, grouped:false, route_ready:true, route_changed:false
  }))};
  state.devices.push({id:"off", active:false, ready:false, listening:true});
  const held = new Map(), posts = [], phases = [], places = [], messages = [];
  let time = 0, solves = 0;
  t.mock.method(performance, "now", () => time);
  t.mock.method(globalThis, "setTimeout", (fn, ms) => ms === 1800 ?
    timer(() => { time += ms; fn(); }, 0) : timer(fn, ms));
  const opts = {
    signal:ctrl.signal,
    async api(path, body) {
      if (path === "api/measurement_status") return structuredClone(state);
      assert.equal(path, "api/mute");
      const {id, owner, muted, probe_ms} = body;
      const d = state.devices.find(d => d.id === id);
      assert.match(owner, /^[a-f0-9]{32}$/);
      assert.notEqual(id, "off");
      assert.equal(body.revision, 8);
      assert.equal(body.instance, String(state.devices.indexOf(d)).repeat(32));
      posts.push(body);
      if (muted) {
        assert.equal(body.session, d.session);
        assert.equal(probe_ms, 0);
        if (held.has(id)) throw Error("Fremde Messung");
        held.set(id, owner);
      } else {
        assert.equal(held.get(id), owner);
        if (probe_ms) {
          assert.equal(probe_ms, 450);
          assert.equal(d.muted, true);
        } else held.delete(id);
      }
      Object.assign(d, {muted, probe_ms});
      return {ok:true};
    },
    say(message) { messages.push(message); },
    async ready(name, role) {
      assert.equal(held.size, 0);
      places.push([name, role]);
    },
    async capture(seconds) {
      assert.equal(seconds, 5.4);
      phases.push(state.devices.slice(0, count).map(d => d.muted ? "mute" : d.probe_ms));
      const frame = time * 48;
      time += 5400;
      return {frame, rate:48000, samples:{length:259200}, index:phases.length};
    },
    analyse(data) {
      assert.equal(held.size, 0, "All gates must be released before analysis");
      return data.index;
    },
    dsp:{
      stamp(index) { return "stamp" + index; },
      solve(first, targets, last) { solves++; return {first, targets, last}; }
    }
  };
  return {state, held, posts, phases, places, messages, ctrl, opts, run:() => WalkSession.run(opts),
    solves:() => solves, tick:ms => { time += ms; }};
}

for (const count of [1, 2, 4]) {
  test("MacBook, paired captures of " + count + " active speakers, MacBook", async t => {
    const f = fixture(t, count);
    const original = structuredClone(f.state.devices.slice(0, count));
    const {solution, devices} = await f.run();
    assert.deepEqual(devices, original);
    assert.deepEqual(f.places, [["MacBook","first"], ...original.map(d => [d.name,"target"]), ["MacBook","last"]]);
    const mute = original.map(() => "mute");
    const phases = [mute];
    for (const d of original) for (const probe of [0,450])
      phases.push(original.map(item => item === d ? probe : "mute"));
    assert.deepEqual(f.phases, [...phases,mute]);
    assert.deepEqual(solution, {first:"stamp1", last:"stamp" + (2*count+2),
      targets:original.map((d,i) => ({id:d.id, latency_ms:d.latency_ms, probe_ms:450,
        normal:"stamp"+(2*i+2), shifted:"stamp"+(2*i+3)}))});
    assert.equal(f.held.size, 0);
    assert.equal(f.solves(), 1);
    assert.ok(f.messages.length > phases.length);
  });
}

test("Refuse absent, grouped, unsafe or busy playback before touching any gate", async t => {
  for (const count of [0,5]) {
    const f = fixture(t, count);
    await assert.rejects(f.run());
    assert.equal(f.posts.length, 0);
  }
  for (const patch of [{grouped:true},{route_changed:true},{route_ready:false},{latency_reset:true},
      {latency_ignored:true},{muted:true},{probe_ms:450},{listening:true},{clock_ready:false},
      {measurable:false},{online:false},{entity:"media_player.box_0"}]) {
    const f = fixture(t);
    Object.assign(f.state.devices[1], patch);
    await assert.rejects(f.run());
    assert.equal(f.posts.length, 0);
  }
});

test("Reject a clock, route, session, level or membership change, including the final status", async t => {
  for (const key of ["generation","session","resyncs","trims","drops","input_gaps","gaps","volume_pct",
      "route_stamp","active","revision","probe_ms","instance","latency_ms","last"]) {
    const f = fixture(t);
    const d = f.state.devices[0], capture = f.opts.capture;
    f.opts.capture = async s => {
      const data = await capture(s);
      if (key === "revision") f.state.revision++;
      else if (key === "active") d.active = false;
      else if (key !== "last") d[key] += 1;
      return data;
    };
    if (key === "last") f.opts.analyse = data => {
      if (data.index === 6) d.gaps++;
      return data.index;
    };
    await assert.rejects(f.run(), undefined, key);
    assert.equal(f.solves(), 0);
    assert.equal(f.held.size, 0);
  }
});

test("A foreign gate acquired during setup is never released by the walk", async t => {
  const f = fixture(t);
  const api = f.opts.api;
  f.opts.api = async (path, body) => {
    if (body?.id === "speaker1") f.held.set(body.id, "foreign");
    return api(path, body);
  };
  await assert.rejects(f.run(), /Fremde Messung/);
  assert.deepEqual([...f.held], [["speaker1","foreign"]]);
  assert.equal(f.posts.filter(p => !p.muted && p.id === "speaker1").length, 0);
});

test("Abort even while capture or the next user tap is pending", async t => {
  for (const stage of ["ready", "capture"]) {
    const f = fixture(t);
    f.opts[stage] = () => { queueMicrotask(() => f.ctrl.abort()); return new Promise(() => {}); };
    await assert.rejects(f.run(), {name:"AbortError"});
    assert.equal(f.held.size, 0);
    assert.equal(f.solves(), 0);
  }
});

test("Abort releases confirmed gates immediately and also releases late acknowledgements", async t => {
  const f = fixture(t), api = f.opts.api;
  let confirm;
  f.opts.api = async (path, body) => {
    const result = await api(path, body);
    if (body?.muted && body.id === "speaker1") {
      queueMicrotask(() => f.ctrl.abort());
      await new Promise(resolve => { confirm = resolve; });
    }
    return result;
  };
  await assert.rejects(f.run(), {name:"AbortError"});
  assert.deepEqual([...f.held.keys()], ["speaker1"]);
  confirm();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(f.held.size, 0);
  assert.equal(f.solves(), 0);
});

test("Attempt every release even if one fails and never report a result", async t => {
  const f = fixture(t), api = f.opts.api;
  f.opts.api = async (path, body) => {
    if (body?.muted === false && body.id === "speaker0") throw Error("offline");
    return api(path, body);
  };
  await assert.rejects(f.run(), /Freigabe/);
  assert.deepEqual([...f.held.keys()], ["speaker0"]);
  assert.equal(f.solves(), 0);
});

test("Handle expired leases, missing microphone samples and failed DSP without writing", async t => {
  for (const stage of ["lease","frame","dsp","capture"]) {
    const f = fixture(t), capture = f.opts.capture;
    f.opts.capture = async seconds => {
      const data = await capture(seconds);
      if (stage === "lease") f.tick(3000);
      if (stage === "frame") data.frame = 0;
      if (stage === "capture") throw Error("Mikrofon fehlt");
      return data;
    };
    if (stage === "dsp") f.opts.dsp.stamp = () => { throw Error("Testton fehlt"); };
    await assert.rejects(f.run());
    assert.equal(f.held.size, 0);
    assert.equal(f.solves(), 0);
  }
});
