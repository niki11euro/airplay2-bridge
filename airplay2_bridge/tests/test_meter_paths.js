/* Synthetic microphone PCM. No microphone, network or audio output. */
"use strict";
const {test} = require("node:test");
const assert = require("node:assert/strict");
const {nominal, RATE, RECORD, sweep, analyse, evaluatePair, evaluateRounds} = require("../ui/meter.js");

// Generate independent arrivals in seconds on the source clock. Sample them
// on a second clock to exercise the browser's real matched filter/resampler.
function render(start, arrivals, rate = 48000, ppm = 0) {
  const frame = Math.round(start*rate);
  const samples = new Float32Array(Math.round(RECORD*rate));
  const step = (1 + ppm/1e6)/rate;
  for (const [t, gain] of arrivals) {
    const first = Math.max(0, Math.floor(t/step) - frame);
    const end = Math.min(samples.length, Math.ceil((t+.04)/step) - frame);
    for (let i=first; i<end; i++) samples[i] += .04*gain*sweep((frame+i)*step-t);
  }
  return analyse({samples, rate, frame});
}

function path(start, taps, rate, ppm) {
  const arrivals = [];
  for (const [ms, gain] of taps) {
    const k0 = Math.floor(start-ms/1000)-1;
    for (let k=k0; k<=k0+6; k++) arrivals.push([nominal(k)/RATE+ms/1000, gain]);
  }
  return render(start, arrivals, rate, ppm);
}

test("A stronger MacBook reflection cannot bias all three rounds", () => {
  for (const mac of [[[0,.32],[12,1]], [[0,.52],[26,1]]]) {
    const rounds = [220,260,240].map((s,i) => {
      const start = .813 + i*14.75;
      const ref = path(start, mac);
      const pair = path(start+7.485, [...mac,[s+30,1],[s+37,.2]]);
      return evaluatePair(ref, pair, s);
    });
    assert.deepEqual(evaluateRounds(rounds,100), {late:30, value:70});
  }
});

test("Repeated weak precursors on either speaker invalidate a reflected measurement", () => {
  const start = .813, pairStart = start + 7.485;
  const mac = [[0,1],[14,.2]], faint = [[0,.13],[14,.92]];
  assert.throws(() => evaluatePair(path(start,mac), path(pairStart,[...mac,[250,.13],[264,.92]]),220),
    /mehrere/);
  assert.throws(() => evaluatePair(path(start,faint), path(pairStart,[...faint,[250,.8]]),220),
    /mehrere/);
});

test("The strongest temporal code wins only if competing pulses are clearly weaker", () => {
  const origin = 1.65 - nominal(1)/RATE;
  const pattern = (phase, level) => [-1,1].map(d =>
    [1.65+(nominal(phase+d)-nominal(phase))/RATE, level]);
  const reference = gain => render(0, [[1.65,1.1], ...pattern(1,1), ...pattern(2,gain)]);
  const pair = path(7.5, [[origin*1000,1],[origin*1000+205,.8]]);
  const result = evaluatePair(reference(.52), pair, 220);
  assert.ok(result.delays.every(ms => Math.abs(ms+15) < .15));
  assert.throws(() => evaluatePair(reference(.98), pair, 220), /Testmuster am MacBook/);
});

test("Capture clock drift and a common step preserve the signed difference", () => {
  for (const [rate,ppm,jump] of [[44100,140,23], [48000,-140,-23]]) {
    const ref = path(3.2, [[0,1],[14,.24]], rate, ppm);
    const pair = path(10.73, [[jump,1],[jump+14,.24],[jump+210,.7]],rate,ppm);
    const result = evaluatePair(ref,pair,240);
    assert.ok(result.delays.every(ms => Math.abs(ms+30)<.2));
  }
});

test("A negative clock discontinuity cannot leave an in-window reflection as reference", () => {
  const ref = path(.813, [[0,1],[14,.42]]);
  const pair = path(8.298, [[-35,1],[-21,.42],[215,.8]]);
  assert.throws(() => evaluatePair(ref,pair,220), /schwanken/);
});

test("One to fourteen misplaced pulses cannot form a two-vote alias", () => {
  // There can be four arrivals per capture. Every pair of their code
  // positions must have a unique spacing, even across a period boundary.
  for (let d=1; d<=3; d++) {
    const gaps = Array.from({length:15}, (_,k) => nominal(k+d)-nominal(k)).sort((a,b)=>a-b);
    assert.ok(gaps.slice(1).every((gap,i) => gap-gaps[i] >= RATE*.020));
  }
  const ref = path(.813,[[0,1]]);
  for (let seconds=1; seconds<=14; seconds++) {
    const pair = path(8.298, [[0,1],[seconds*1000+250,.8]]);
    assert.throws(() => evaluatePair(ref,pair,220));
  }
});

test("Out-of-band images cannot masquerade as an in-band sweep after decimation", () => {
  for (const rate of [44100,48000,96000]) {
    const samples = new Float32Array(Math.round(rate*RECORD));
    for (let k=0;k<4;k++) {
      const first = Math.round(nominal(k)/RATE*rate);
      for (let i=0;i<.04*rate;i++) samples[first+i] = .15*sweep(i/rate, 2*Math.PI*12000*i/rate);
    }
    assert.throws(() => analyse({rate,frame:0,samples}),/Testsignal/);
  }
});

test("Even a single split two-vote round is insufficient evidence", () => {
  const groups = [220,260,240].map((separationMs,i) =>
    ({separationMs, attempts:2, delays:i === 1 ? [6,14] : [10,10]}));
  assert.throws(() => evaluateRounds(groups,100),/schwanken/);
});

test("Clipping in original frames cannot be hidden by downsampling", () => {
  const rate=48000, samples=new Float32Array(RECORD*rate);
  for (let i=1;i<500;i+=4) samples[i]=1;
  assert.throws(()=>analyse({rate,frame:0,samples}),/übersteuert/);
});
