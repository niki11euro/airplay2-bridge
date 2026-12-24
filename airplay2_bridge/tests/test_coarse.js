/* FFMPEG=/path/to/ffmpeg node --test tests/test_coarse.js
 * Generated WAV and a stereo MP3 round trip. No hardware or network.
 */
"use strict";
const {test} = require("node:test");
const assert = require("node:assert/strict");
const {spawnSync} = require("node:child_process");
const meter = require("../ui/meter.js");
const ffmpeg = process.env.FFMPEG || "ffmpeg";
const skip = !process.env.FFMPEG && !!spawnSync(ffmpeg,["-version"],{stdio:"ignore"}).error;
const rate = 48000, probes = [450,480,420];
const starts = [.813, 15.731, 30.65];

function transcode(data, ...args) {
  const proc = spawnSync(ffmpeg,["-v","error","-i","pipe:0","-t","48","-ar",String(rate),...args,"pipe:1"],
    {input:data,maxBuffer:16*1024*1024});
  assert.equal(proc.status,0,proc.stderr?.toString());
  return proc.stdout;
}

function pcm(data) {
  const bytes = transcode(data,"-ac","1","-f","f32le");
  return new Float32Array(bytes.buffer,bytes.byteOffset,bytes.length/4);
}

async function room() {
  const wav = Buffer.from(await meter.wav().arrayBuffer());
  const mac = pcm(wav);
  const radio = pcm(transcode(wav,"-ac","2","-c:a","libmp3lame","-b:a","320k","-f","mp3"));
  // Align only the piped codec's fixed delay before simulating the actual
  // residual. The app does not see either the alignment or the source PCM.
  let best = -Infinity, lag = 0;
  for (let d=0; d<=2500; d++) {
    let score = 0;
    for (let j=0; j<1920; j++) score += mac[j]*radio[j+d];
    if (score>best) { best=score; lag=d; }
  }
  assert.ok(best>1 && lag<2500);
  function capture(index, paired, residual) {
    const frame = Math.round((starts[index]+(paired ? 7.485 : 0))*rate);
    const samples = new Float32Array(Math.round(meter.RECORD*rate));
    const speed = 1 + [60,-75,40][index]*1e-6;
    const jump = paired ? [-11,7,3][index] : 0;
    const gain = [.56,.89,.73][index];
    let seed = 134 + index;
    for (let i=0; i<samples.length; ++i) {
      const t = Math.round((frame+i)*speed) - jump*48;
      const u = t + lag - (residual + probes[index])*48;
      // The room response varies between captures and successive pulses.
      const reflection = [43,51,59][Math.floor(t/rate)%3];
      const a = mac[t]+.23*mac[t-14*48]+(paired ? .27 : .08)*mac[t-reflection*48];
      const b = paired ? gain*(radio[u]+.32*radio[u-(6+index)*48]) : 0;
      seed = (Math.imul(seed,1664525)+1013904223)>>>0;
      samples[i] = .25*(a+b+.006*(seed/4294967296-.5));
    }
    return meter.analyse({samples,frame,rate});
  }
  return capture;
}

test("Coarse MP3 diagnosis at 0 ms, including arrivals beyond the following reference pulse",
    {skip}, async () => {
  const capture = await room();
  const references = probes.map((_,i) => capture(i,false,0));
  const measure = (residual, i) => meter.measurePair(references[i],capture(i,true,residual),probes[i]);
  const series = [];
  for (const residual of [850,700]) {
    const rows = probes.map((_,i) => measure(residual,i));
    series.push(rows);
    for (const row of rows) {
      assert.ok(row.delays.length>=2);
      assert.ok(row.delays.every(ms => Math.abs(ms-residual)<1));
    }
    assert.deepEqual(meter.evaluateRounds(rows,0),{late:residual,value:null});
  }
  // Individually clear paths with incompatible delays give no diagnosis.
  assert.throws(() => meter.evaluateRounds([series[0][0],series[1][1],series[0][2]],0));
});

test("MP3 at 15 timing phases and nine offsets accepts only correct signed results",
    {skip}, async () => {
  const capture = await room();
  const previous = [...starts];
  try {
    for (let n=0;n<15;n++) {
      starts.splice(0,3,n+.813,n+15.731,n+20.65);
      const refs=probes.map((_,i)=>capture(i,false,0));
      for (const residual of [-558,-292,-251,0,7,558,700,850,1116]) {
        const rows=probes.map((p,i)=>meter.measurePair(refs[i],capture(i,true,residual),p));
        const result=meter.evaluateRounds(rows,0);
        const label = `phase ${n}, residual ${residual} ms`;
        assert.ok(result.late===residual,label); // +0 and -0 both mean synchronized playback.
        assert.equal(result.value,Math.abs(residual)>180 ? null : 0-residual,label);
        if (Math.abs(residual)>320) {
          assert.ok(rows.every(row => row.coarse && row.delays.length>=3),label);
        }
      }
    }
  } finally { starts.splice(0,3,...previous); }
});
