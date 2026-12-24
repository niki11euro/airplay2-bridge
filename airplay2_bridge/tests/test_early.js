/* Synthetic microphone PCM checks for a renderer arriving before the MacBook.
 * No audio output, network traffic or access to a physical microphone.
 */
"use strict";
const {test} = require("node:test");
const assert = require("node:assert/strict");
const {RATE, RECORD, nominal, sweep, analyse, evaluatePair, evaluateRounds, measurePair} =
  require("../ui/meter.js");
const probes = [450,480,420];
const starts = [.813,15.731,30.65];

function capture(start, taps) {
  const rate = 48000, frame = Math.round(start*rate);
  const samples = new Float32Array(Math.round(RECORD*rate));
  for (let k=Math.floor(start)-3; k<=start+RECORD+3; k++) {
    for (const [ms,level] of taps) {
      const t = nominal(k)/RATE+ms/1000;
      const end = Math.min(samples.length,Math.ceil((t+.04)*rate)-frame);
      for (let i=Math.max(0,Math.floor(t*rate)-frame); i<end; i++) {
        samples[i] += .04*level*sweep((frame+i)/rate-t);
      }
    }
  }
  return analyse({samples,frame,rate});
}

const refs = starts.map(s => capture(s,[[0,1],[14,.2]]));
const early = p => [[0,1],[14,.2],[p-558,.75],[p-550,.16]];
function rounds(taps, measure=measurePair) {
  return probes.map((p,i) => measure(refs[i],capture(starts[i]+7.485,taps(p,i)),p));
}

test("A renderer 558 ms early, including a direct path just before the guard, is diagnostic only", () => {
  // The first direct arrival is 108 ms early. Only its 8 ms reflection is
  // inside the initial 106 ms guard. The second probe arrives 78 ms early.
  const rows = rounds(early);
  assert.ok(rows.every(r => r.coarse && r.delays.length>=3));
  assert.deepEqual(evaluateRounds(rows,0),{late:-558,value:null});
});

test("Fine measurement alone must not retry an early path as a reference", () => {
  assert.throws(() => rounds(early,evaluatePair), /schwanken/);
});

test("An 8 ms late renderer retains its normal signed fine adjustment", () => {
  const rows = rounds(p => [[0,1],[14,.2],[p+8,.75],[p+16,.16]]);
  assert.ok(rows.every(r => !r.coarse));
  assert.deepEqual(evaluateRounds(rows,0),{late:8,value:-8});
});

for (const [name,taps,reason] of [
  ["MacBook alone", () => [[0,1],[14,.2]], /zweite Lautsprecher/],
  ["silent MacBook", p => [[p-558,1],[p-550,.30]], /MacBook-Ton/],
  ["negative MacBook clock step", p => [[-35,1],[-21,.48],[p-5,.74]], /schwanken/],
  ["late MacBook reflection and a competing renderer", p => [[-78,1],[0,.60],[p-80,.8]], /mehrere/],
  ["weak alternative reference", p => [[p-558,.8],[0,.24]], /schwanken/],
]) {
  test("Reject an ambiguous or missing path during capture — "+name, () => {
    assert.throws(() => rounds(taps),reason);
  });
}

for (const [name,taps] of [
  ["late MacBook reflection", () => [[-78,1],[0,.60]]],
  ["late MacBook reflection and faint renderer", p => [[-78,1],[0,.60],[p-80,.14]]],
  ["varying clock step", (_p,i) => [[[-85,-71,-92][i],1],[0,.60]]],
  ["inconsistent early sources", (p,i) => [[0,1],[14,.2],[p-[530,558,576][i],.8]]],
  ["mixed early and fine paths", (p,i) => [[0,1],[14,.2],[p-(i===1?558:5),.8]]],
]) {
  test("Reject individually plausible but incompatible rounds — "+name, () => {
    const rows = rounds(taps);
    assert.ok(rows.some(r => r.coarse));
    assert.throws(() => evaluateRounds(rows,0), /schwanken/);
  });
}
