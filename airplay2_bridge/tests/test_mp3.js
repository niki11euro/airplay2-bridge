/* FFMPEG=/path/to/ffmpeg node --test tests/test_mp3.js
 * All audio lives in memory. Mimic a decoder with compensated encoder delay,
 * then inject configurable delays and room reflections in the PCM domain.
 */
"use strict";
const {test} = require("node:test");
const assert = require("node:assert/strict");
const {spawnSync} = require("node:child_process");
const m = require("../ui/meter.js");
const ff = process.env.FFMPEG || "ffmpeg";
const available = !spawnSync(ff, ["-version"], {stdio:"ignore"}).error;
function convert(input, ...args) {
  const proc = spawnSync(ff, ["-v","error","-i","pipe:0",...args,"pipe:1"],
    {input, maxBuffer:16*1024*1024});
  assert.equal(proc.status, 0, proc.stderr.toString());
  return proc.stdout;
}
function decode(input) {
  const b = convert(input,"-ar","48000","-ac","1","-t","31","-f","f32le");
  return new Float32Array(b.buffer,b.byteOffset,b.length/4);
}
test("MP3 speaker and direct reference, 45 synthetic room paths", {skip:!available && !process.env.FFMPEG}, async () => {
  const wav = Buffer.from(await m.wav().arrayBuffer());
  const mp3 = convert(wav,"-t","32","-ar","48000","-ac","2","-c:a","libmp3lame","-b:a","320k","-f","mp3");
  const direct = decode(wav), target = decode(mp3);
  const rate = 48000;
  // Remove only the fixed encoder/decoder delay of the piped MP3 fixture.
  // Align on the known waveform by cross-correlation, independently of m.analyse.
  let best = -Infinity, lag = 0;
  for (let j=0;j<=2500;j++) {
    let v=0;
    for (let i=0;i<1920;i++) v+=direct[i]*target[i+j];
    if (v>best) { best=v; lag=j; }
  }
  assert.ok(lag<2500 && best>1);
  function capture(start, n, separation, actual) {
    const samples = new Float32Array(Math.round(rate*m.RECORD));
    const frame = Math.round(start*rate);
    const step = 1 + (n%9-4)*25e-6;
    const gain = .45 + (n%7)*.23;
    let seed=43;
    for (let i=0;i<samples.length;i++) {
      const t = Math.round((frame+i)*step) - (separation ? (n%13-6)*3*48 : 0);
      const u = t + lag - (actual+separation)*48;
      const a = .42*direct[t]+direct[t-12*48]+.18*direct[t-26*48];
      const b = separation ? gain*(.85*target[u]+.38*target[u-8*48]) : 0;
      seed = (Math.imul(seed,1664525)+1013904223)>>>0;
      samples[i] = .25*(a+b+.01*(seed/4294967296-.5));
    }
    return m.analyse({rate,frame,samples});
  }
  let worst=0;
  for (let n=0;n<45;n++) {
    const s = [450,480,420][n%3];
    const actual = [-87,-22,0,13,35][n%5];
    const start = .245 + n*.337;
    const ref = capture(start,n,0,actual);
    const both = capture(start+7.485,n,s,actual);
    const stats = m.evaluatePair(ref,both,s);
    for (const ms of stats.delays) worst = Math.max(worst,Math.abs(ms-actual));
  }
  console.log("Maximum absolute error (ms)",worst);
  assert.ok(worst<=.3);
});
