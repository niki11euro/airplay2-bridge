// Synthetic 48 kHz microphone samples. No playback, hardware or network.
"use strict";
const {test} = require("node:test");
const assert = require("node:assert/strict");
const {RATE, RECORD, nominal, sweep, analyse, evaluatePair, evaluateRounds} = require("../ui/meter.js");
const probes = [450,480,420];
const starts = [.813, 15.731, 30.65];

function capture(start, {probe, residual=0, gain=.8, extra=[], fixed, reflection=7}={}) {
  const rate = 48000, frame = Math.round(start*rate);
  const samples = new Float32Array(Math.round(RECORD*rate));
  function add(t, gain) {
    const end = Math.min(samples.length, Math.ceil((t+.04)*rate)-frame);
    for (let i=Math.max(0, Math.floor(t*rate)-frame); i<end; ++i) {
      samples[i] += .04*gain*sweep((frame+i)/rate-t);
    }
  }
  for (let k=Math.floor(start)-2; k<start+RECORD+1; k++) {
    const t = nominal(k)/RATE;
    add(t,1);
    add(t+.014,.2);
    if (!probe) continue;
    // Changes to the reference room response do not track the probe.
    if (extra.length) add(t+extra[(k%extra.length+extra.length)%extra.length]/1000,.5);
    const at = t+(fixed ?? (probe+residual))/1000;
    add(at,gain);
    add(at+reflection/1000,.20*gain);
  }
  return analyse({samples, rate, frame});
}

const muted = starts.map(start => capture(start));
function compare(options, offsets=probes) {
  const rows = offsets.map((probe,i) =>
    evaluatePair(muted[i],capture(starts[i]+7.485,{...options,probe}),probe));
  return evaluateRounds(rows,-850);
}

test("A 251 ms early renderer and a late renderer yield diagnostic evidence only", () => {
  for (const residual of [-320,-263,-251,-181,181,193,320]) {
    assert.deepEqual(compare({residual}), {late:residual,value:null});
  }
});

test("Larger probe delays do not change signed fine corrections", () => {
  for (const residual of [-180,-16,0,7,180]) {
    assert.deepEqual(compare({residual}), {late:residual,value:-850-residual});
  }
});

test("Out-of-range direct arrivals and their reflections cannot produce a value", () => {
  for (const residual of [-339,-321,321]) {
    assert.throws(() => compare({residual,reflection:23}));
  }
});

test("Missing target, fixed room echoes and mixed probe sets cannot corroborate a correction", () => {
  assert.throws(() => compare({gain:0}));
  assert.throws(() => compare({gain:0,extra:[51]}));
  assert.throws(() => compare({fixed:420}));
  const rows = [450,260,420].map(separationMs => ({separationMs,delays:[7,7,7],attempts:3}));
  assert.throws(() => evaluateRounds(rows,-850));
});

test("A weak, nearly aligned target survives stronger changing MacBook reflections", () => {
  const result = compare({residual:7,gain:.23,extra:[43,51,59]});
  assert.deepEqual(result, {late:7,value:-857});
  assert.deepEqual(compare({residual:-12,gain:.23,extra:[51]}), {late:-12,value:-838});
});
