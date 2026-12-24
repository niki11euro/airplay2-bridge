/* Timing fixtures only: synthetic correlation peaks, no audio or microphone. */
'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const {stamp, solve} = require('../ui/walk.js');
const {nominal, RATE} = require('../ui/meter.js');
const ms = RATE / 1000;

function trace(at, lag = 0, {phase = 0, ppm = 0, length = 5400, bass = true,
  others = [], jitter = [0], missing = [], wrong = false} = {}) {
  const start = at * ms;
  const env = new Float32Array(length * ms - 480);
  const marks = new Set();
  let peak = 0;
  for (const [delay, level] of [[lag, 1], ...others]) {
    const first = Math.floor((at - phase - delay) / 1000) - 2;
    for (let k = first; k <= first + 12; k++) {
      if (missing.includes(k)) continue;
      const offset = (nominal(k) + delay * ms) * (1 + ppm / 1e6);
      const i = Math.round(phase * ms + offset + jitter[Math.abs(k) % jitter.length] * ms - start);
      if (i < 25 || i >= env.length - 25) continue;
      env[i] += level * (1 - .04 * Math.abs(k % 3));
      env[i-6] = .21 * env[i]; env[i+6] = .19 * env[i];
      if (bass && (k % 4 === 0 || wrong)) marks.add(i);
      if (env[i] > env[peak]) peak = i;
    }
  }
  return {start, env, peak, rms: .024, marked: i => marks.has(i)};
}

function walk(options = {}) {
  const {base = 0, lag = 211, shifted = lag + 450, end = 103000} = options;
  const take = (time, delay = 0) => stamp(trace(base + time, delay, options));
  const first = take(0), last = take(end);
  const target = {id: 'echo', normal: take(21012, lag), shifted: take(32845, shifted),
    probe_ms: 450, latency_ms: 0};
  return {first, last, target, take};
}

test('Every phase of the actual meter cadence, with or without the bass marker', () => {
  for (const bass of [false, true]) {
    for (let k = 0; k < 60; k++) {
      const {first, last, target} = walk({phase: k*1000 + 34, bass, lag: -558, length: 5400});
      const r = solve(first, [target], last);
      assert.deepEqual(r.results, [{id: 'echo', lag_ms: -558, spread_ms: 0, suggested_ms: 558}]);
      assert.ok(first.hits >= 4);
      assert.ok(JSON.stringify(first).length < 200);
      assert.deepEqual(Object.keys(first).sort(), ['at','hits','length','marker','phase','spread_ms','start']);
    }
  }
});

test('One sample clock, two rooms, positive and negative drift across the phase wrap', () => {
  for (const ppm of [-149, -65, 75, 150]) {
    const {first, target, last, take} = walk({phase: ppm > 0 ? 14997 : 3, ppm, end: 129000,
      jitter: [-.08, .02, .12, 0, .04], length: 7000});
    const radio = {id: 'radio', latency_ms: -370, normal: take(81000, -709),
      shifted: take(92733, -259), probe_ms: 450};
    const {drift_ms, results} = solve(first, [target, radio], last);
    assert.ok(Math.abs(drift_ms - ppm * .129) < 1);
    assert.deepEqual(results.map(r => [r.id, r.lag_ms, r.suggested_ms]),
      [['echo', 211, -211], ['radio', -709, 339]]);
    assert.ok(results.every(r => r.spread_ms <= 2));
  }
});

test('Quiet stationary Mac and room reflections cannot override the near speaker', () => {
  const {first, last, target} = walk({lag: 390, others: [[0, .25], [433, .18]], bass: false});
  assert.equal(solve(first, [target], last).results[0].lag_ms, 390);
  const echo = stamp(trace(13951, 0, {others:[[16, .38]]}));
  assert.equal(echo.phase, 0);
});

test('Ambiguous echoes, louder reflection with a precursor, missing pulses and conflicting markers', () => {
  for (const others of [[[13,.88]], [[-25,.32]], [[267,1]], [[-501, .68]]]) {
    assert.throws(() => stamp(trace(350, 0, {others})));
  }
  assert.throws(() => stamp(trace(350, 0, {missing:[2,3,4]})));
  assert.throws(() => stamp(trace(350, 0, {wrong:true})));
  assert.throws(() => stamp(trace(350, 0, {jitter:[0,0,9]})));
  const empty = trace(0);
  empty.env.fill(0);
  assert.throws(() => stamp(empty));
});

test('Reject stationary background, wrong shift, excessive delay, drift and a missing clock interval', () => {
  for (const options of [{lag:0, shifted:0}, {lag:100, shifted:558}, {ppm:350},
    {lag:1501}, {lag:-1501}, {lag:601, shifted:151}, {end:186000}]) {
    const {first, target, last} = walk(options);
    assert.throws(() => solve(first, [target], last));
  }
  const {first, last, target} = walk();
  assert.throws(() => solve(first, [], last));
  assert.throws(() => solve(last, [target], first));
  assert.throws(() => solve(first, [{...target, shifted: target.normal}], last));
  assert.throws(() => solve(first, [{...target, latency_ms:-1800}], last));
  assert.throws(() => solve(first, [target], {...last, phase:last.phase + 99*ms}));
  assert.throws(() => solve(first, [target], stamp(trace(103000, 0, {phase:15000}))));
});
