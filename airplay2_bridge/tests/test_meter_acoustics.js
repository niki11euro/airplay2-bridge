/* node --test tests/test_meter_acoustics.js
 * Synthetic air path and buffered renderer. No microphone or speaker access.
 */
"use strict";
const {test} = require("node:test");
const assert = require("node:assert/strict");
const {analyse, delay, sweep, RECORD} = require("../ui/meter.js");

function pulse(t) {
  const second = Math.floor(t);
  return sweep(t - second - [0,0,.020,.080,.160,.060,.200,.180,.120,0,.120,.220,.180,.100,.140][(second % 15 + 15) % 15]);
}

function capture(start, {paired = false, shift = 0, target = -25, buffered = 0, gain = .9,
                         reflection = .2, volume = 1, extra = 0} = {}) {
  const rate = 24000;
  const frame = Math.round(start * rate);
  const samples = new Float32Array(RECORD * rate);
  for (let n = 0; n < samples.length; n++) {
    const t = (frame+n) / rate - shift/1000;
    const a = volume * (pulse(t) + reflection*pulse(t-.014));
    const b = (paired !== (n < buffered*rate)) ?
      gain*pulse(t-target/1000) + extra*pulse(t-.049) : 0;
    samples[n] = .045*(a+b) + .0005*Math.sin(391.27*n);
  }
  return analyse({samples, rate, frame});
}

test("A buffered pulse in each segment does not mask the renderer at different phases", () => {
  for (const phase of [.05,.75,1.7,2.025,3.8,4.52]) {
    const ref = capture(phase, {buffered:.7});
    const pair = capture(phase+6.075, {buffered:.7, paired:true});
    assert.ok(Math.abs(delay(ref, pair)+25) < 1);
  }
});
test("A common time step between captures preserves the signed relative delay", () => {
  const ref = capture(1.05);
  for (const shift of [-5, -3, 3, 5]) {
    for (const target of [-29,32]) {
      const pair = capture(7.25, {paired:true, shift, target});
      assert.ok(Math.abs(delay(ref, pair)-target) < 1);
    }
  }
});
test("A clock step must not reverse the proposed correction", () => {
  const ref = capture(.24);
  const pair = capture(6.39, {paired:true, shift:4, target:-5, gain:.7});
  assert.throws(() => delay(ref, pair));
});
test("One much louder copy without the target is not a zero-delay measurement", () => {
  const ref = capture(1.05);
  assert.throws(() => delay(ref, capture(7.1, {volume:1.75})));
  assert.throws(() => delay(ref, capture(7.1, {paired:true, gain:.025})));
});
test("Inconclusive capture with two competing targets is rejected", () => {
  const ref = capture(.30);
  const pair = capture(6.55, {paired:true, extra:.85});
  assert.throws(() => delay(ref, pair));
});
test("A weaker target can be resolved when the pattern remains unambiguous", () => {
  const ref = capture(.55);
  const pair = capture(6.79, {paired:true, gain:.16, target:35});
  assert.ok(Math.abs(delay(ref, pair)-35) < 1);
});

// Simulate the receiver changing only its own PCM delay for each comparison.
const {recommendation} = require("../ui/meter.js");
const rounds = [220, 260, 240];
const starts = [.813, 15.731, 30.65];
function airPath(start, arrivals, ppm = 0) {
  const rate = 24000;
  const frame = Math.round(start * rate);
  const samples = new Float32Array(RECORD * rate);
  for (let i = 0; i < samples.length; i++) {
    const t = (frame+i)/rate * (1+ppm/1e6);
    let value = .00045*Math.sin(i*.082);
    for (const [ms, gain] of arrivals) value += .04*gain*pulse(t-ms/1000);
    samples[i] = value;
  }
  return analyse({samples, rate, frame});
}
const mac = [[0, 1], [14, .21]];
const reference = starts.map(s => airPath(s, mac));
function compare(i, extra) {
  const pair = airPath(starts[i]+7.485, [...mac, ...extra]);
  return delay(reference[i], pair, rounds[i]);
}
test("A room reflection 8 ms after a nearly aligned target cannot become the adjustment", () => {
  for (const actual of [-.4,0,.4]) {
    const results = rounds.map((s,i) => compare(i, [[s+actual,.8],[s+actual+8,.27]]));
    assert.ok(results.every(x => Math.abs(x-actual) < .15));
    assert.equal(recommendation(results,-850).value,-850);
  }
});
test("A louder early reflection still follows the direct target pulse", () => {
  const values = rounds.map((s,i) => compare(i, [[s+12,.58],[s+20,.84]]));
  assert.deepEqual(recommendation(values,100), {late:12,value:88});
});
test("Separated measurements accept both endpoints and reject out-of-range arrivals", () => {
  for (const dt of [-180,180]) {
    const results = rounds.map((s,i) => compare(i, [[s+dt,.8],[s+dt+8,.27]]));
    assert.ok(results.every(x => Math.abs(x-dt) < .15));
  }
  for (const dt of [-181,181]) {
    rounds.forEach((s,i) => assert.throws(() => compare(i, [[s+dt,.8],[s+dt+8,.27]])));
  }
  // The direct arrival is out of range, its later reflection alone is not.
  rounds.forEach((s,i) => assert.throws(() => compare(i, [[s-196,.8],[s-173,.27]])));
});
test("A missing target cannot be inferred from a changed reference level or reflection", () => {
  rounds.forEach((s,i) => {
    assert.throws(() => compare(i, []));
    assert.throws(() => compare(i, [[14,.23]]));
    assert.throws(() => compare(i, [[0,.8]]));
  });
});
test("Stationary false arrivals, competing targets and unsupported offsets are rejected", () => {
  const values = rounds.map((s,i) => compare(i, [[255,.7]]));
  assert.throws(() => recommendation(values,100));
  rounds.forEach((s,i) => assert.throws(() => compare(i, [[s-50,.7],[s+50,.72]])));
  assert.throws(() => delay(reference[0],reference[0],200));
});
test("The known separation is removed before combining independent measurements", () => {
  const values = rounds.map((s,i) => {
    const ppm = [75,-50,60][i];
    const start = starts[i];
    const ref = airPath(start, mac, ppm);
    const pair = airPath(start+7.485, [[3,1],[17,.21],[s-27,.66]], ppm);
    return delay(ref,pair,s);
  });
  assert.deepEqual(recommendation(values,-850), {late:-30, value:-820});
});

const {evaluatePair, evaluateRounds} = require("../ui/meter.js");
// Synthetic clock jitter is applied separately to each pulse. The capture
// clock stays continuous and no position information reaches the estimator.
function jitterPath(start, {jump=0, macGain=1, gain=0, separation=0, residual=0,
                            clock=[0], jitter=[0], wrongCadence=false}={}) {
  const rate=24000, frame=Math.round(start*rate);
  const samples = new Float32Array(RECORD*rate);
  const signal = wrongCadence ? t => sweep(t-Math.floor(t)) : pulse;
  for(let n=0;n<samples.length;n++) {
    const t = (frame+n)/rate - jump/1000;
    const i = Math.floor(t+.12);
    const macT = t-clock[i%clock.length]/1000;
    const targetT = macT-(separation+residual+jitter[i%jitter.length])/1000;
    samples[n] = .04 * (macGain*(signal(macT)+.21*signal(macT-.014)) +
                   gain*(signal(targetT)+.25*signal(targetT-.008))) + .0005*Math.cos(n*.044);
  }
  return analyse({samples, rate, frame});
}

test("Local reference alignment tolerates jitter in the muted and combined captures", () => {
  const results = rounds.map((s,i) => {
    const ref = jitterPath(starts[i], {clock:[.8,-.8]});
    const pair = jitterPath(starts[i]+7.485, {jump:[-17,14,18][i], clock:[.8,-.8],
       gain:1.7, separation:s, residual:21, jitter:[-2,2]});
    const result = evaluatePair(ref,pair,s);
    assert.ok(result.delays.length >= 2 && result.delays.every(ms=>Math.abs(ms-21)<2.1));
    assert.deepEqual(Object.keys(result).sort(), ["anchors","attempts","delays","separationMs","shiftMs"]);
    return result;
  });
  const result = evaluateRounds(results,100);
  assert.ok(Math.abs(result.value-79)<=2);
});
test("A single bad target pulse cannot set the correction", () => {
  const data = rounds.map((s,i) => evaluatePair(reference[i],
      jitterPath(starts[i]+7.485, {separation:s, gain:1, residual:-24, jitter:[0,0,0,19,0]}),s));
  assert.deepEqual(evaluateRounds(data,-850), {late:-24,value:-826});
});
test("Wrong reference cadence and missing speakers are distinguished", () => {
  const regular = jitterPath(.8, {wrongCadence:true});
  const normal = jitterPath(8.298, {separation:220, gain:1});
  assert.throws(() => evaluatePair(regular,normal,220),/Testmuster am MacBook/);
  const onlyTarget = jitterPath(8.298,{macGain:0, separation:220, gain:1});
  assert.throws(() => evaluatePair(reference[0],onlyTarget,220),/MacBook-Ton/);
  assert.throws(() => evaluatePair(reference[0],jitterPath(8.298),220),/zweite Lautsprecher/);
});
test("A speaker displaced by an entire pulse cannot be misidentified as the next one", () => {
  const results = () => rounds.map((s,i) => evaluatePair(reference[i],
     airPath(starts[i]+7.485,[...mac,[s+1000,.8]]),s));
  assert.throws(() => evaluateRounds(results(),100));
});
test("All three distinct delays must support the same residual", () => {
  const data = rounds.map(separationMs=>({separationMs,delays:[7,9,13],attempts:3}));
  assert.deepEqual(evaluateRounds(data,100),{late:9,value:91});
  assert.throws(() => evaluateRounds([data[0],data[0],data[2]],100));
  assert.throws(() => evaluateRounds([data[0],data[1]],100));
  assert.throws(() => evaluateRounds(rounds.map(separationMs => ({separationMs, delays:[-4,+4], attempts:2})),100));
  assert.throws(() => evaluateRounds([data[0],data[1],{...data[2],delays:[8,18,18]}],100));
  assert.throws(() => evaluateRounds([data[0],data[1],{...data[2],delays:[7,9],attempts:4}],100));
  assert.throws(() => evaluateRounds([data[0],data[1],{...data[2],delays:[8,8,NaN]}],100));
  assert.throws(() => evaluateRounds(rounds.map((s,i) => evaluatePair(reference[i],
    airPath(starts[i]+7.485,[...mac,[250,.9]]),s)),100));
});
