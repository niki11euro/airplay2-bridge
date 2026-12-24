// Entirely synthetic music, independent room responses and sample clocks.
// No recordings, external libraries, speaker access or network required.
"use strict";
const {test} = require("node:test");
const assert = require("node:assert/strict");
const {musicLag, musicPair, musicResult} = require("../ui/meter.js");
const rate = 12000, probes = [450,480,420];

function random(seed) {
  return () => (seed=(Math.imul(seed,1664525)+1013904223)>>>0)/4294967296-.5;
}

// A 124.8 bpm percussion track, changing chords, harmonic partials and
// independent channel noise. The 481 ms beat is deliberately close to a probe.
function source(kind="mix", seed=9) {
  const noise = random(seed), left = new Float32Array(9*rate), right = new Float32Array(left.length);
  const chords = [[0,3,7],[0,3,10],[0,5,8],[0,5,7]];
  let a=0, b=0, c=0;
  for (let i=0; i<left.length; i++) {
    const t=i/rate, beat=t*2.08, ix=Math.floor(beat), d=beat-ix, step=beat*4%1;
    let y;
    if (kind==="noise") y=noise();
    else if (kind==="tone") y=.5*Math.sin(2*Math.PI*t*330);
    else {
      const kick=.85*Math.exp(-d*10)*Math.sin(2*Math.PI*(d*23+1.6*(1-Math.exp(-60*d))));
      const hat=.32*noise()*Math.exp(-step*8)*(Math.floor(beat*4)%4===2?1:.6);
      const snare=(ix%2)*.6*noise()*Math.exp(-d*12);
      y=kick+hat+snare;
      if (kind!=="beat") {
        let synth=0;
        for (const note of chords[(ix>>2)%4]) {
          const pitch=220*Math.pow(2,note/12);
          for (let h=1; h<=9; h++) synth+=Math.sin(2*Math.PI*(t*pitch*h+.05*Math.sin(t*7)))/h*.12;
        }
        a=.8*a+.2*noise(); b=.3*b+.7*noise(); c=.92*c+.08*noise();
        const voice=.2*(a-b)*Math.max(0,Math.sin(t*7.3))+.3*c;
        const bass=beat%2<1?55:48.999;
        y=(kind==="mix"?1:.1)*y+synth*(.6+.4*Math.sin(t*3))+voice+.24*Math.sin(2*Math.PI*t*bass);
      }
    }
    left[i]=y;
    right[i]=.95*y+.04*noise();
  }
  return [left,right];
}

function capture([a,b], {lag=450,gain=.7,echo=.3,start=1.5,stereo=.25,ambient=.002,skew=60}={}) {
  const samples = new Float32Array(rate*3.6), noise=random(33), origin=Math.round(start*rate);
  function radioSample(j) {
    const h=Math.floor(j), f=j-h;
    return (1-stereo)*(a[h]+(a[h+1]-a[h])*f)+stereo*(b[h]+(b[h+1]-b[h])*f);
  }
  for (let i=0; i<samples.length; i++) {
    const j=origin+i, k=j-lag*12+(i-samples.length/2)*skew/1e6;
    const mac=.8*a[j]+.2*a[j-1]+echo*a[j-12*14]-.13*a[j-12*43];
    const radio=.52*radioSample(k)+.3*radioSample(k-1)+.18*radioSample(k-2)
      +echo*radioSample(k-6*12)-.12*radioSample(k-35*12);
    samples[i]=.13*(mac+gain*radio)+ambient*noise();
  }
  return {samples,rate};
}

test("Three distinct probes establish order and sign, without a proposed setting", () => {
  const tracks=probes.map((_,i)=>source("mix",9+i));
  const solo=tracks.map(track=>capture(track,{gain:0,start:4.7}));
  for (const late of [-660,-560,-292,-120,0,180,360]) {
    const rows=probes.map((probe,i)=>{
      const pair=capture(tracks[i],{lag:probe+late,gain:.75,echo:.31,start:1.75+i*.643,
        skew:(i-1)*60,stereo:.7});
      const row=musicPair(solo[i],pair,probe);
      assert.deepEqual(Object.keys(row).sort(),["lagMs","separationMs"]);
      assert.ok(Math.abs(row.lagMs-Math.abs(probe+late))<=.5);
      return row;
    });
    const result=musicResult(rows);
    assert.deepEqual(Object.keys(result).sort(),["late","residuals","spread"]);
    assert.equal(result.late,late);
    assert.ok(result.spread<=1 && result.residuals.every(r=>Math.abs(r-late)<=.5));
  }
});

test("Reject a pre-existing echo, solo rhythm, missing speaker or interrupted capture", () => {
  const track=source(), solo=capture(track,{gain:0}), echoed=capture(track,{lag:469});
  assert.throws(()=>musicPair(echoed,echoed,450));
  assert.throws(()=>musicPair(solo,solo,450));
  assert.throws(()=>musicPair(solo,{...echoed,rate:44100},450));
  assert.throws(()=>musicPair(solo,echoed,470));
  assert.throws(()=>musicLag(capture(source("beat"),{gain:0}).samples));
  assert.throws(()=>musicLag(new Float32Array(rate*3.6)));
  assert.throws(()=>musicLag(echoed.samples.slice(0,rate)));
  assert.throws(()=>musicLag(new Float32Array(rate*3.6).fill(1)));
});

test("Stationary echoes, mixed signs, duplicate probes and invalid distances never pass", () => {
  const rows=probes.map(separationMs=>({separationMs,lagMs:separationMs+12}));
  assert.throws(()=>musicResult(rows.map(r=>({...r,lagMs:481}))));
  assert.throws(()=>musicResult([rows[0],rows[0],rows[2]]));
  assert.throws(()=>musicResult(rows.slice(1)));
  for (const lagMs of [NaN,Infinity,-420,79,901,400]) {
    assert.throws(()=>musicResult([rows[0],rows[1],{...rows[2],lagMs}]));
  }
});

test("225 simulated music and control clips reject uncertain spacing instead of guessing", () => {
  let accepted=0, rejectedControls=0;
  for (const kind of ["mix","beat","quiet","noise","tone"]) {
    const track=source(kind);
    for (let i=0; i<45; i++) {
      const gain=i%5===0 ? 0 : .35+(i%7)*.2;
      const lag=[451,482,425,390,538,315,767,190,429,612,406,473,508][i%13];
      const input=capture(track,{lag,gain,echo:.12+.08*(i%6),start:1.6+i*.061,
        skew:(i%9-4)*25,stereo:(i%7)*.15});
      if (gain===0 || kind==="tone") {
        assert.throws(()=>musicLag(input.samples),/Musik/);
        rejectedControls++;
        continue;
      }
      let result;
      try { result=musicLag(input.samples); }
      catch (err) { assert.match(err.message,/Musik/); continue; }
      assert.ok(result.confidence>0 && result.confidence<=1);
      assert.ok(Math.abs(result.lagMs-lag)<=.5,`${kind} #${i}: expected ${lag}, got ${result.lagMs}`);
      accepted++;
    }
  }
  assert.equal(rejectedControls,81);
  assert.ok(accepted>=120, `Only ${accepted} of 144 dual-source clips resolved`);
  console.log(`Accurate dual-source clips ${accepted}/144, rejected controls ${rejectedControls}/81`);
});
