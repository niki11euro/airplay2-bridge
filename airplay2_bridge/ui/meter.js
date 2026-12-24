/* Local acoustic fine adjustment. No recording leaves this document. */
(() => {
  "use strict";
  if (typeof AudioWorkletProcessor !== "undefined") {
    class MeterInput extends AudioWorkletProcessor {
      constructor() {
        super();
        this.block = new Float32Array(2048);
        this.used = 0;
      }
      process(inputs) {
        const channel = inputs[0]?.[0];
        if (!channel) { this.used = 0; return true; }
        for (let i = 0; i < channel.length; i++) {
          if (!this.used) this.start = currentFrame + i;
          this.block[this.used++] = channel[i];
          if (this.used === this.block.length) {
            this.port.postMessage({frame: this.start, samples: this.block});
            this.used = 0;
          }
        }
        // The output stays silent. The microphone is never played back.
        return true;
      }
    }
    registerProcessor("bridge-meter-input", MeterInput);
    return;
  }

  const RATE = 12000, PULSE = 0.04, MAX_MS = 180, RECORD = 3.6;
  // All fifteen successive gaps differ by at least 20 ms. A buffered pulse must not appear
  // to be a small, repeatable residual against the neighbouring pulse.
  const shifts = [0,0,20,80,160,60,200,180,120,0,120,220,180,100,140];
  const nominal = k => k*RATE + RATE/1000 * shifts[((k % shifts.length) + shifts.length) % shifts.length];
  const unclear = "Die Töne waren nicht eindeutig. Bitte beide Lautsprecher ähnlich laut einstellen und das Messgerät ruhig halten.";
  const interrupted = "Die Wiedergabe oder die Aufnahme wurde unterbrochen. Bitte neu messen.";
  const median = values => [...values].sort((a, b) => a - b)[Math.floor(values.length / 2)];
  const signed = n => (n > 0 ? "+" : "") + n + " ms";

  function sweep(t, phase = 0) {
    if (t <= 0 || t >= PULSE) return 0;
    const edge = Math.min(1, t / .004, (PULSE - t) / .004);
    return Math.sin(Math.PI * 2 * t * (620 + (3560 - 620) * t / (2 * PULSE)) + phase)
      * (.5 - .5 * Math.cos(Math.PI * edge));
  }

  function wav() {
    // One uninterrupted track. Looping a short file can reset the AirPlay clock.
    // The timing code repeats every 15 pulses, the audible marker every four.
    const rate = 24000, period = new Int16Array(60*rate);
    for (let k = 0; k < 60; k++) {
      const start = nominal(k)*2;
      for (let i = 0; i < PULSE * rate; i++) period[start+i] = Math.round(sweep(i/rate) * 5100);
      if (k % 4 === 0) {
        for (let i=0; i<.084*rate; i++) {
          const t = i/rate, edge = Math.min(1,t/.004,(.084-t)/.004);
          const bass = Math.sin(2*Math.PI*t*(530-270*t/(2*.084)));
          period[start+PULSE*rate+i] = Math.round(4400*bass*(.5-.5*Math.cos(Math.PI*edge)));
        }
      }
    }
    const raw = new ArrayBuffer(44 + rate * 2 * 180);
    const view = new DataView(raw);
    const ascii = (pos, str) => [...str].forEach((v, i) => view.setUint8(pos + i, v.charCodeAt(0)));
    const u32 = (pos, v) => view.setUint32(pos, v, true);
    const u16 = (pos, v) => view.setUint16(pos, v, true);
    ascii(0, "RIFF"); u32(4, raw.byteLength - 8); ascii(8, "WAVEfmt ");
    u32(16, 16); u16(20, 1); u16(22, 1); u32(24, rate); u32(28, rate * 2);
    u16(32, 2); u16(34, 16); ascii(36, "data"); u32(40, raw.byteLength - 44);
    const data = new Int16Array(raw, 44);
    for (let i = 0; i < data.length; i += period.length) data.set(period, i);
    return new Blob([raw], {type: "audio/wav"});
  }

  // Centre a short low-pass FIR on each requested sample. Direct decimation
  // folds sounds near 12 kHz into the 620–3560 Hz sweep band. Index 0 stays
  // on the first input frame, independent of the microphone sample rate.
  function resample(samples, rate) {
    if (!Number.isFinite(rate) || rate < RATE || rate > 192000 || samples.length < rate)
      throw Error("Bitte das eingebaute Mikrofon des iPads verwenden.");
    let clipped = 0;
    for (let i=0; i<samples.length; ++i) {
      if (!Number.isFinite(samples[i])) throw Error(interrupted);
      if (Math.abs(samples[i]) >= .999) clipped++;
    }
    if (clipped > 20*rate/RATE) throw Error("Der Ton übersteuert. Bitte die Lautstärke reduzieren.");
    if (rate === RATE) return samples;
    const radius = Math.ceil(rate/2400), cutoff = 2*5300/rate;
    const phases = Array.from({length:65}, (_,p) => {
      const weights = new Float32Array(2*radius+1);
      let sum = 0;
      for (let i=-radius; i<=radius; i++) {
        const x = i-p/64;
        if (Math.abs(x) > radius) continue;
        const sinc = x === 0 ? cutoff : Math.sin(Math.PI*cutoff*x)/(Math.PI*x);
        sum += weights[i+radius] = sinc * (.5+.5*Math.cos(Math.PI*x/radius));
      }
      return weights.map(w => w/sum);
    });
    const audio = new Float32Array(Math.floor(samples.length*RATE/rate));
    for (let j=0; j<audio.length; j++) {
      const t = j*rate/RATE, i = Math.floor(t), start = i-radius;
      const kernel = phases[Math.round((t-i)*64)];
      const end = Math.min(kernel.length, samples.length-start);
      let value = 0;
      for (let k=Math.max(0,-start); k<end; k++) value += kernel[k]*samples[start+k];
      audio[j] = value;
    }
    return audio;
  }

  // Level of the original microphone block, independent of sweep correlation.
  // Never infer input volume from the match strength of a particular waveform.
  function recordedLevel(samples) {
    let power = 0;
    for (const x of samples) {
      if (!Number.isFinite(x)) throw Error(interrupted);
      power += x*x;
    }
    return Math.max(-120,Math.min(0,Math.round(10*Math.log10(Math.max(1e-12,power/samples.length)))));
  }

  // Match a swept tone in quadrature to tolerate different loudspeaker phases.
  // Time uses the continuous capture sample counter, not JavaScript callbacks.
  function analyse({samples, rate, frame}) {
    const n = Math.round(PULSE * RATE), p = new Float32Array(n), q = new Float32Array(n);
    let scale = 0;
    for (let j = 0; j < n; j++) {
      p[j] = sweep(j / RATE); q[j] = sweep(j / RATE, Math.PI/2);
      scale += p[j] * p[j];
    }
    if (!Number.isFinite(frame)) throw Error(interrupted);
    const audio = resample(samples,rate);
    const env = new Float32Array(audio.length - n);
    let energy = 0, peak = 0;
    for (let i = 0; i < env.length; i++) {
      let x = 0, y = 0;
      for (let j = 0; j < n; j++) {
        const v = audio[i + j];
        x += v * p[j]; y += v * q[j];
      }
      const power = (x*x + y*y) / (scale*scale);
      env[i] = Math.sqrt(power);
      energy += power;
      if (env[i] > env[peak]) peak = i;
    }
    const rms = Math.sqrt(energy / env.length);
    if (!(env[peak] > Math.max(.0001, 8*rms))) {
      throw Error("Das Testsignal wurde nicht erkannt.");
    }
    // Test only the possible group heads for the low 530 -> 260 Hz marker.
    // The local closure is discarded with the correlation trace. An absent
    // marker (e.g. at the edge of a recording) provides no negative evidence.
    function marked(i) {
      const start = i+n, count = Math.round(.084*RATE);
      if (start+count>audio.length) return false;
      let x=0, y=0, power=0;
      for (let j=0;j<count;j++) {
        const t=j/RATE, angle=2*Math.PI*t*(530-135*t/.084), v=audio[start+j];
        x+=v*Math.cos(angle); y+=v*Math.sin(angle); power+=v*v;
      }
      const energy=x*x+y*y;
      return energy>.16*count*power && 2*Math.sqrt(energy)>.23*count*env[i];
    }
    return {env, start: frame * RATE / rate, peak, rms, marked};
  }

  function strongest(env, center, width) {
    let pick = Math.max(0, Math.round(center) - width);
    const end = Math.min(env.length - 1, Math.round(center) + width);
    for (let i = pick + 1; i <= end; i++) if (env[i] > env[pick]) pick = i;
    return pick;
  }

  // The target moves by a different known number of PCM frames in each
  // round. An unchanged room echo cannot satisfy the three residuals.
  function separatedPeak(extra, zero, level, noise, separationMs, ratio) {
    const unit = RATE * ratio / 1000;
    // Include a guard band so an early, out-of-range direct arrival cannot
    // leave an in-range reflection as the only apparent peak.
    // Keep even very early pulses outside the permitted window for rejection.
    // Otherwise an early direct arrival can be hidden by clipping this window.
    const limit = limitFor(separationMs);
    // A very early MacBook reflection can dominate a weak target. For the
    // longer probes keep a 20 ms rejection guard before the earliest useful
    // arrival, instead of treating the whole room tail as a potential target.
    const lo = zero + Math.round((limit === MAX_MS ? 8 : separationMs-limit-20) * unit);
    const hi = zero + Math.round((separationMs + limit + 14) * unit);
    const floor = Math.max(.14 * level, 5 * noise);
    let maximum = 0;
    for (let i = lo; i <= hi; i++) maximum = Math.max(maximum, extra[i]);
    if (maximum < floor) return null;
    let first = null;
    for (let i = lo; i <= hi; i++) {
      if (extra[i] < floor || extra[i] <= extra[i-1] || extra[i] < extra[i+1]) continue;
      // Suppress the small correlation sidelobes of a single swept pulse.
      if (strongest(extra, i, 18) !== i) continue;
      if (first === null) {
        // Take the leading direct pulse, even if a close reflection is louder.
        // A very weak precursor or two distant competing sounds are ambiguous.
        if (extra[i] < .32 * maximum) throw Error(unclear);
        first = i;
      } else if (i - first > 22 * unit && extra[i] >= .72 * extra[first]) {
        throw Error(unclear);
      }
    }
    return first === null ? null : first - zero;
  }

  const samplesPerMs = RATE / 1000;
  const probes = [450, 480, 420], legacyProbes = [220, 260, 240];
  const DIAGNOSTIC_MS = 320;
  const limitFor = ms => probes.includes(ms) ? DIAGNOSTIC_MS : MAX_MS;
  const refMissing = "Testmuster am MacBook nicht eindeutig. Bitte nur den Testton abspielen.";
  const pairMissing = "Der MacBook-Ton ist nicht mehr klar erkennbar, sobald beide spielen. Stelle den anderen Lautsprecher etwas leiser.";
  const targetMissing = "Der zweite Lautsprecher ist nicht deutlich genug zu hören. Prüfe, ob er spielt, und stelle das MacBook bei Bedarf leiser.";
  const multiple = "Das Mikrofon hat mehrere ähnlich starke Töne erfasst. Versetze das iPad etwas und miss erneut.";
  const varying = "Die gemessenen Laufzeiten schwanken zu stark. Bitte neu messen.";
  const outside = "Der Versatz ist für den Feinabgleich zu groß. Zuerst den Zeitwert grob einstellen.";
  function center(values) {
    const sorted = [...values].sort((a,b) => a-b);
    return (sorted[(sorted.length-1) >> 1]+sorted[sorted.length >> 1])/2;
  }

  // Collect distinct local arrivals, then take the first cluster supported by
  // at least two thirds of the pulses. Each pulse contributes at most one vote.
  // A strong later reflection must not replace the first recurring arrival.
  function leadingPath(rows, lo, hi, spread) {
    const peaks = [];
    for (const row of rows) {
      const {env, pos, floor} = row;
      const end = Math.min(env.length - 1, pos + hi);
      for (let i = Math.max(0, pos + lo); i <= end; i++) {
        if (env[i] < floor || env[i] <= env[i-1] || env[i] < env[i+1]) continue;
        if (strongest(env, i, 18) === i) peaks.push({row, i, offset:i-pos});
      }
    }
    peaks.sort((a,b) => a.offset - b.offset);
    for (let j = 0; j < peaks.length; j++) {
      const votes = new Map();
      for (let k=j; k < peaks.length && peaks[k].offset <= peaks[j].offset + spread; k++) {
        const peak = peaks[k];
        if (!votes.has(peak.row)) votes.set(peak.row, peak.i);
      }
      if (votes.size >= Math.max(2, Math.ceil(rows.length*2/3))) return votes;
    }
    return null;
  }

  function directMarks(ref, marks) {
    // Code discovery starts on the strongest copy. Rebase the room response
    // and the predicted clock together if a weaker direct path precedes it.
    const rows = marks.map(({i,k}) => ({env:ref.env, pos:i, k,
      floor:Math.max(.10*ref.env[i], 4*ref.rms)}));
    const direct = leadingPath(rows, -80*samplesPerMs, 0, samplesPerMs);
    if (!direct) throw Error(refMissing);
    const result = Array.from(direct, ([row,i]) => ({i, k:row.k, level:ref.env[i]/ref.env[row.pos]}));
    if (center(result.map(m => m.level)) < .25) throw Error(multiple);
    return result.sort((a,b) => a.k-b.k);
  }

  function referenceProfile(ref, separated) {
    const candidates = [];
    // A renderer may still play one buffered target pulse just after mute.
    // Prefer a late reference anchor, but keep the earlier pulses for validation.
    let pivot = RATE;
    for (let i = pivot + 1; i < ref.env.length; i++) {
      if (ref.env[i] > ref.env[pivot]) pivot = i;
    }
    if (ref.env[pivot] < 5*ref.rms) throw Error(refMissing);
    for (let phase = 0; phase < shifts.length; phase++) {
      const pattern = [];
      for (let k = phase - 4; k <= phase + 4; k++) {
        const expected = pivot + nominal(k) - nominal(phase);
        if (expected < 0 || expected >= ref.env.length) continue;
        const i = strongest(ref.env, expected, separated ? 48 : 24);
        if (ref.env[i] >= Math.max(ref.env[pivot] * (separated ? .25 : .38), 4*ref.rms)) pattern.push({i, k});
      }
      if (pattern.length >= 3) candidates.push(pattern);
    }
    if (!candidates.length) throw Error(refMissing);
    if (candidates.length > 1) {
      // Some reflected peaks can spell a second code. Require a clear winner
      // across the other pulses, since every hypothesis shares the same pivot.
      const score = pattern => pattern.reduce((sum,{i}) => sum + (i === pivot ? 0 : ref.env[i]), 0);
      candidates.sort((a,b) => score(b) - score(a));
      if (!separated || score(candidates[1]) >= .75*score(candidates[0])) throw Error(refMissing);
    }
    const marks = separated ? directMarks(ref, candidates[0]) : candidates[0];
    const first = marks[0], last = marks[marks.length - 1];
    // The muted capture identifies the pulse code and room response.
    // Do not extrapolate a clock rate from two noisy peaks across the pause.
    const ratio = separated ? 1 : (last.i - first.i) / (nominal(last.k) - nominal(first.k));
    if (!separated && (Math.abs(ratio - 1) > .0005 ||
        marks.some(({i,k}) => Math.abs(i - first.i - (nominal(k)-nominal(first.k))*ratio) > 6))) throw Error(unclear);
    const refLevel = center(marks.map(m => ref.env[m.i]));
    // Up to 480 ms + 320 ms + 15 ms guard. The shortest code gap is 860 ms.
    const widest = separated ? Math.round(RATE * .820) : RATE/2-60;
    const room = new Float32Array(widest * 2 + 1);
    // Only repeated features describe the reference room response. A single
    // buffered radio pulse must not hide that radio for the entire comparison.
    let witness = 0;
    for (let d = -widest; d <= widest; d++) {
      const levels = [];
      for (const {i} of marks) {
        if (i+d < 0 || i+d >= ref.env.length) continue;
        const echo = strongest(ref.env, i+d, 6);
        levels.push(ref.env[echo]/ref.env[i]);
      }
      levels.sort((a,b) => a-b);
      const level = levels.length >= 2 ? levels[Math.floor((levels.length-1)/2)] : 0;
      room[d + widest] = level;
      if (d >= 36 && d < 960 && level > (witness ? room[witness] : .09)) witness = d + widest;
    }
    return {marks, first, ratio, refLevel, room, witness, widest};
  }

  // Search for a common displacement of the MacBook pulses in the second
  // capture. Even at the closest allowed separation a fine-adjustment target is at least 100 ms later.
  function pairAnchors(ref, pair, marks, refLevel, diagnostic, guardMs=80) {
    const origin = ref.start - pair.start + center(marks.map(m => m.i - nominal(m.k)));
    const width = 26 * samplesPerMs;
    const expected = [];
    for (let k = Math.floor(-origin/RATE) - 1; ; k++) {
      const pos = Math.round(origin + nominal(k));
      if (pos >= pair.env.length - width) break;
      if (pos >= width) expected.push(pos);
    }
    if (expected.length < 2) throw Error(pairMissing);
    const floor = Math.max(.15 * refLevel, 4 * pair.rms);
    // Include a guard before the accepted range. Otherwise a negative clock
    // step can hide every direct pulse while its reflections still fall inside.
    const direct = leadingPath(expected.map(pos => ({env:pair.env, pos, floor})),
                               -width-guardMs*samplesPerMs, width, 4*samplesPerMs);
    if (!direct) throw Error(pairMissing);
    const found = Array.from(direct, ([row,i]) => ({i, pos:row.pos}))
      .filter(({i}) => pair.env[i] < 4 * refLevel);
    if (found.length < Math.ceil(expected.length*2/3)) throw Error(pairMissing);
    const shift = center(found.map(m => m.i - m.pos));
    diagnostic.shift_ms = Math.round(shift / samplesPerMs);
    if (Math.abs(shift) > width) throw Error(varying);
    const anchors = found.filter(m => Math.abs(m.i - m.pos - shift) <= 3*samplesPerMs);
    if (anchors.length < Math.max(2, Math.ceil(expected.length*2/3))) throw Error(pairMissing);
    return {anchors, shift};
  }

  function consensus(values, total) {
    if (values.length < 2) throw Error(varying);
    const mid = center(values);
    const support = values.filter(x => Math.abs(x - mid) <= 4).sort((a,b) => a-b);
    if (support.length < Math.max(2, Math.ceil(total*2/3))) throw Error(varying);
    // Two separate, well-supported arrivals must not be averaged into a
    // correction that was never heard.
    for (let i=1; i<support.length; i++) {
      if (support[i] - support[i-1] > 5) throw Error(varying);
    }
    return support;
  }

  // Match a second copy of the complete timing code. The originating pulse
  // can be outside the capture, e.g. +850 ms plus 450 ms of probe delay.
  // Never interpret the nearest MacBook pulse as the corresponding pulse.
  function coarsePath(ref, pair, separationMs, marks, anchors, shift) {
    const unit = samplesPerMs;
    const origin = ref.start - pair.start + center(marks.map(m => m.i - nominal(m.k))) + shift;
    const times = [];
    for (let k=Math.floor(-origin/RATE)-3; origin+nominal(k)<pair.env.length+2*RATE; k++)
      times.push({k,pos:origin+nominal(k)});
    const level = center(anchors.map(a => pair.env[a.i]));
    const floor = Math.max(.12*level, 4.5*pair.rms);
    const votes = [];
    for (let i=1;i<pair.env.length-1;i++) {
      const gain = pair.env[i];
      if (gain<floor || gain<=pair.env[i-1] || gain<pair.env[i+1] ||
          strongest(pair.env,i,18)!==i) continue;
      // Require three different pulses, at least two clear of the reference.
      // At most one extra vote may sit close to a distinct MacBook peak.
      const near = times.find(t => Math.abs(i-t.pos)<7*unit);
      if (near) {
        // A 978 or 1038 ms path can be only 2 ms before the next pulse.
        // Confirm a distinct reference peak at its predicted position,
        // never the preceding target selected by a first-arrival search.
        const mac = strongest(pair.env,near.pos,Math.round(.75*unit));
        if (gain < .32*level || !(pair.env[mac] >= .45*level) ||
            Math.abs(i-mac)<1.75*unit || strongest(pair.env,mac,18)!==mac) continue;
      }
      for (const {k,pos} of times) {
        const delay = (i-pos)/unit-separationMs;
        if (Math.abs(delay)<=1451 && Math.abs(delay+separationMs)>=65) votes.push({k,i,delay,gain,near});
      }
    }
    votes.sort((a,b) => a.delay-b.delay);
    const candidates = [];
    for (let j=0;j<votes.length;j++) {
      const group = new Map();
      for (let l=j;l<votes.length && votes[l].delay-votes[j].delay<=3;l++) {
        const v=votes[l];
        if (!group.has(v.k)) group.set(v.k,v);
      }
      if (group.size<3 || [...group.values()].filter(v=>v.near).length>1) continue;
      const hits = [...group.values()], delays=hits.map(v=>v.delay), mid=center(delays);
      const attempts = times.filter(t => {
        const pos=t.pos+(mid+separationMs)*unit;
        return pos>=0 && pos<pair.env.length;
      }).length;
      if (attempts<hits.length || attempts>4) continue;
      candidates.push({mid,delays,attempts,hits,strength:center(hits.map(v=>v.gain))});
    }
    if (!candidates.length) return null;
    const high = Math.max(...candidates.map(c=>c.strength));
    const strong = candidates.filter(c=>c.strength>=.32*high);
    const path = strong[0];
    if (Math.abs(Math.round(path.mid))<=DIAGNOSTIC_MS) return null;
    if (Math.abs(Math.round(path.mid))>1450 || strong.some(c=>c.mid-path.mid>70)) throw Error(multiple);
    // The two recordings share one clock. If the bass marker was clear in
    // both, it must belong to the same phase of the four-pulse pattern.
    const head = marks.find(m=>ref.marked(m.i));
    if (head && path.hits.some(v=>(v.k-head.k)%4!==0 && pair.marked(v.i))) throw Error(multiple);
    return {separationMs, coarse:true, delays:path.delays, attempts:path.attempts,
      anchors:anchors.length, shiftMs:shift/unit};
  }

  function measurePair(ref,pair,separationMs,diagnostic={}) {
    return evaluatePair(ref,pair,separationMs,diagnostic,true);
  }

  function evaluatePair(ref, pair, separationMs, diagnostic = {}, scan = false) {
    if (![...probes,...legacyProbes].includes(separationMs)) throw Error("Ungültige Testverzögerung.");
    const {marks, refLevel, room, widest} = referenceProfile(ref, true);
    let alignment;
    try {
      alignment = pairAnchors(ref, pair, marks, refLevel, diagnostic);
    } catch (e) {
      // A real early renderer can itself trigger the early reference guard.
      // Reconsider only for diagnostic measurements. Do not retry fine matching.
      if (!scan || !probes.includes(separationMs) || e.message !== varying ||
          !(diagnostic.shift_ms < -26)) throw e;
      const alt = {};
      const {anchors, shift} = pairAnchors(ref, pair, marks, refLevel, alt, 0);
      const ratio = center(anchors.map(a=>pair.env[a.i])) / refLevel;
      if (anchors.length<3 || ratio<.35 || ratio>2.4) throw e;
      const early = coarsePath(ref,pair,separationMs,marks,anchors,shift);
      if (!early || !early.coarse || early.delays.length<3) throw e;
      const delta = center(early.delays)+separationMs;
      if (delta > -65) throw e;
      const before = delta+shift/samplesPerMs;
      if (Math.abs(before-diagnostic.shift_ms)>3) {
        // A direct target just before the guard may have a reflection in
        // the guard. Search further back only to confirm that earlier arrival.
        if (before >= -106 || before >= diagnostic.shift_ms) throw e;
        const extended = {};
        try { pairAnchors(ref,pair,marks,refLevel,extended,180); }
        catch (problem) { if (problem.message !== varying) throw e; }
        if (!(Math.abs(before-extended.shift_ms)<=3)) throw e;
      }
      diagnostic.shift_ms = alt.shift_ms;
      return early;
    }
    const {anchors,shift} = alignment;
    const limit = limitFor(separationMs);
    if (scan && probes.includes(separationMs)) {
      const coarse = coarsePath(ref,pair,separationMs,marks,anchors,shift);
      if (coarse) return coarse;
    }
    diagnostic.peaks_ms = [];
    const extra = new Float32Array(room.length);
    const values = [], paths = [];
    let attempts = 0, ambiguous = 0, outOfRange = 0;
    for (const {i} of anchors) {
      const end = (separationMs + limit + 15) * samplesPerMs;
      if (i + end >= pair.env.length) continue;
      attempts++;
      const level = pair.env[i];
      for (let d=0; d<=end; d++) {
        extra[widest+d] = pair.env[i+d] - 1.2*level*room[widest+d];
      }
      // For an optional failure report, one raw strongest arrival per full
      // window, relative to the reference. Never use it to infer a correction.
      const from = Math.round(8*samplesPerMs);
      let strongestAt = from;
      for (let d=from+1; d<=end; d++) {
        if (extra[widest+d] > extra[widest+strongestAt]) strongestAt = d;
      }
      if (extra[widest+strongestAt] >= Math.max(.06*level, 3*pair.rms))
        diagnostic.peaks_ms.push(Math.round(strongestAt/samplesPerMs));
      let pos;
      try {
        pos = separatedPeak(extra, widest, level, pair.rms, separationMs, 1);
      } catch (e) {
        if (e.message !== unclear) throw e;
        ambiguous++;
        continue;
      }
      if (pos === null) continue;
      const ms = pos / samplesPerMs - separationMs;
      if (Math.abs(ms) > limit + 2/samplesPerMs) { outOfRange++; continue; }
      // Check for a repeatable, weaker precursor below the threshold used by
      // separatedPeak. Never turn its louder reflection into a correction.
      paths.push({env:extra.slice(widest, widest+pos+1), pos,
        floor:Math.max(.10*extra[widest+pos], 3.8*pair.rms)});
      values.push(Math.max(-limit, Math.min(limit, ms)));
    }
    if (values.length < Math.max(2, Math.ceil(attempts*2/3))) {
      throw Error(ambiguous ? multiple : outOfRange ? outside : targetMissing);
    }
    const delays = consensus(values, attempts);
    if (leadingPath(paths, -80*samplesPerMs, -2*samplesPerMs, samplesPerMs)) throw Error(multiple);
    // Only numeric timing evidence survives this call. No mic samples, no
    // correlation curves and no browser or audio-device identifiers.
    return {separationMs, delays, attempts, anchors:anchors.length, shiftMs:shift/samplesPerMs};
  }

  function evaluateRounds(results, current) {
    if (!Array.isArray(results) || results.length !== 3 ||
        ![probes,legacyProbes].some(series => series.every(p => results.some(r => r?.separationMs === p)))) {
      throw Error("Für den Vergleich fehlen unterschiedliche Messdurchgänge.");
    }
    const coarse = results.some(r => r.coarse);
    if (coarse && !results.every(r=>r.coarse && probes.includes(r.separationMs)
        && Array.isArray(r.delays) && r.delays.length>=3)) throw Error(varying);
    const limit = coarse ? 1451 : limitFor(results[0].separationMs);
    const groups = results.map(({delays, attempts}) => {
      if (!Array.isArray(delays) || !delays.every(v => Number.isFinite(v) && Math.abs(v)<=limit) ||
          !Number.isInteger(attempts) || attempts < delays.length || attempts > 4) throw Error(varying);
      const group = consensus(delays, attempts);
      if (coarse && group.length<3) throw Error(varying);
      return group;
    });
    consensus(groups.flat(), results.reduce((sum,r) => sum + r.attempts, 0));
    const medians = groups.map(center);
    const common = center(medians);
    // All three independently shifted probes have to corroborate the value.
    // A stationary echo shifts by the probe difference when the probe is subtracted.
    if (medians.some(ms => Math.abs(ms-common)>4)) throw Error(varying);
    const agreed = groups.map((group,i) => {
      const keep = group.filter(v => Math.abs(v-common)<=4);
      if (coarse && keep.length<3) throw Error(varying);
      if (keep.length < Math.max(2,Math.ceil(results[i].attempts*2/3))) throw Error(varying);
      return center(keep);
    });
    // Three coherent but large offsets are useful diagnostic evidence only.
    if (coarse && (Math.abs(Math.round(median(agreed)))<=DIAGNOSTIC_MS ||
        Math.abs(Math.round(median(agreed)))>1450)) throw Error(varying);
    if (coarse || Math.abs(median(agreed)) > MAX_MS)
      return {late:Math.round(median(agreed)), value:null};
    return recommendation(agreed,current);
  }

  function delay(ref, pair, separationMs = 0) {
    if (separationMs !== 0) return center(evaluatePair(ref,pair,separationMs).delays);
    const {first, ratio, refLevel, room, witness, widest} = referenceProfile(ref,false);
    const delays = [], shiftsSeen = [];
    let missed = 0;
    const before = Math.ceil((MAX_MS + 10) * RATE / 1000);
    const after = before;
    const extra = new Float32Array(room.length);
    const origin = first.i + ref.start - pair.start - nominal(first.k)*ratio;
    for (let k = Math.floor(-origin/(RATE*ratio)); ; k++) {
      const expected = origin + nominal(k)*ratio;
      if (expected < before) continue;
      if (expected + after >= pair.env.length) break;
      // Reacquire a slightly shifted reference without silently swapping the
      // roles of two nearby speakers. Require agreement across the whole run.
      let anchor = strongest(pair.env, expected, 24);
      const floor = Math.max(.20 * refLevel, 5 * pair.rms);
      if (pair.env[anchor] < floor) anchor = strongest(pair.env, expected, 72);
      const level = pair.env[anchor];
      if (level < floor || level > 3.5 * refLevel) { missed++; continue; }
      let best = 0, pos = 0;
      extra.fill(0);
      const lo = Math.max(-widest, -anchor);
      const hi = Math.min(widest, pair.env.length - 1 - anchor);
      for (let d = lo; d <= hi; d++) {
        if (Math.abs(d) < 12) continue;
        const strength = pair.env[anchor + d] - 1.2 * level * room[d + widest];
        extra[d + widest] = strength;
        if (strength > best) { best = strength; pos = d; }
      }
      if (best < Math.max(.14 * level, 5 * pair.rms)) {
        // A mere gain increase is not evidence that two speakers are aligned.
        // Require an independently stable reflection while the direct sound grows.
        const at = anchor + witness - widest;
        const reflection = witness && pair.env[strongest(pair.env, at, 12)] / (refLevel * room[witness]);
        if (level > 1.35 * refLevel && Math.abs(anchor - expected) < 12 &&
            reflection > .75 && reflection < 1.25) pos = 0;
        else { missed++; continue; }
      } else {
        for (let d = lo; d <= hi; d++) {
          if (Math.abs(d - pos) > 24 && extra[d + widest] >= .78 * best) throw Error(unclear);
        }
        if (Math.abs(anchor + pos - expected) <= 72) {
          // Both sounds could be the anchor. A clock step must not reverse
          // the proposed adjustment. Require a recognisable reference echo.
          const matches = center => {
            const at = center + witness - widest;
            const relative = pair.env[strongest(pair.env, at, 9)] / pair.env[center];
            return Math.abs(relative - room[witness]) < .4 * room[witness];
          };
          if (!witness || !matches(anchor) || matches(anchor + pos)) throw Error(unclear);
        }
      }
      const ms = pos * 1000 / RATE;
      if (Math.abs(ms) > MAX_MS) throw Error(outside);
      delays.push(ms);
      shiftsSeen.push(anchor - expected);
    }
    if (delays.length < 2 || missed > 1 || Math.max(...delays) - Math.min(...delays) > 3 ||
        Math.max(...shiftsSeen) - Math.min(...shiftsSeen) > 30) throw Error(unclear);
    return median(delays);
  }

  function recommendation(values, current) {
    if (!Number.isInteger(current) || current < -1900 || current > 2000 ||
        values.length !== 3 || !values.every(Number.isFinite) ||
        Math.max(...values) - Math.min(...values) > 8) {
      throw Error("Die drei Messungen weichen zu stark voneinander ab. Kein Wert wurde geändert.");
    }
    const late = Math.round(median(values));
    const value = current - late; // Positive offset delays playback.
    if (value < -1900 || value > 2000) throw Error("Der neue Wert liegt außerhalb des Einstellbereichs.");
    return {late, value};
  }

  /* Local, diagnostic-only estimate of the absolute acoustic echo spacing in
   * music. A single microphone cannot establish which speaker was first. */
  function musicLag(samples,rate=12000) {
    const fail = () => { throw Error("Musik nicht eindeutig. Bitte beide Lautsprecher ähnlich laut einstellen und eine abwechslungsreiche Stelle ohne Pause wählen."); };
    if (!Number.isFinite(rate) || rate<8000 || rate>192000 || !samples ||
        samples.length<rate*3.25 || samples.length>rate*5) fail();
    let clipped=0, energy=0;
    for(let i=0;i<samples.length;i++){
      const x=samples[i];
      energy+=x*x;
      if(Math.abs(x)>=.999)clipped++;
    }
    if(!(energy>samples.length*1e-8) || clipped>samples.length*.0005) fail();

    // Radix-2 FFT. Repeating the forward transform of the positive-frequency
    // log spectrum gives a complex cepstrum up to sign and normalization.
    function fft(x,y) {
      const n=x.length;
      for(let i=1,j=0;i<n;++i){
        let bit=n>>1;
        while(j&bit){j^=bit;bit>>=1;}
        j^=bit;
        if(i<j){
          const a=x[i], b=y[i];
          x[i]=x[j]; y[i]=y[j]; x[j]=a; y[j]=b;
        }
      }
      for(let step=2;step<=n;step*=2){
        const angle=-2*Math.PI/step, c=Math.cos(angle), s=Math.sin(angle);
        const half=step/2;
        for(let base=0;base<n;base+=step){
          let u=1,v=0;
          for(let i=base;i<base+half;++i){
            const j=i+half, a=u*x[j]-v*y[j], b=v*x[j]+u*y[j];
            x[j]=x[i]-a; y[j]=y[i]-b; x[i]+=a; y[i]+=b;
            const t=u*c-v*s;
            v=u*s+v*c; u=t;
          }
        }
      }
    }
    const ms=rate/1000, lo=Math.ceil(80*ms), hi=Math.floor(900*ms);
    function scan(start,end){
      const len=end-start;
      let n=1;
      while(n<len+hi)n*=2;
      const x=new Float64Array(n), y=new Float64Array(n);
      const edge=Math.round(.08*rate);
      for(let i=0;i<len;i++){
        const d=Math.min(i,len-1-i);
        x[i]=samples[start+i]*(d<edge ? .5-.5*Math.cos(Math.PI*d/edge) : 1);
      }
      fft(x,y);
      const bin=n/rate, from=Math.ceil(150*bin), until=Math.floor(Math.min(4600,.45*rate)*bin);
      const radius=Math.round(36*bin);
      const sum=new Float64Array(until+radius+2);
      for(let i=1;i<sum.length-1;i++){
        x[i]=x[i]*x[i]+y[i]*y[i];
        sum[i+1]=sum[i]+x[i];
      }
      const floor=sum[until]/until*1e-5 + 1e-18;
      x.fill(0,0,from); x.fill(0,until); y.fill(0);
      for(let i=from;i<until;i++){
        const local=(sum[i+radius+1]-sum[i-radius])/(2*radius+1);
        const taper=Math.min(1,(i-from)/(120*bin),(until-i)/(250*bin));
        x[i]=Math.log(.08+x[i]/(local+floor))*taper*local/(local+floor);
      }
      fft(x,y);
      let at=lo,power=0;
      for(let i=lo;i<=hi;i++){
        x[i]=Math.sqrt(x[i]*x[i]+y[i]*y[i]);
        power+=x[i]*x[i];
        if(x[i]>x[at])at=i;
      }
      const rms=Math.sqrt(power/(hi-lo+1));
      let second=0;
      for(let i=lo;i<=hi;i++)if(Math.abs(i-at)>2*ms)second=Math.max(second,x[i]);
      return {x,at,rms,ratio:x[at]/second,z:x[at]/rms};
    }
    // Independent check in short windows. A metronomic bass line can dominate
    // a cepstrum despite no second speaker. Demand consistent broadband phase
    // differences, including between the beats and in both parts of the clip.
    function coherence(lag){
      let n=1;
      while(n<rate*.07)n*=2;
      const a=new Float64Array(n),b=new Float64Array(n);
      const c=new Float64Array(n),d=new Float64Array(n);
      const window=Float64Array.from({length:n},(_,i)=>.5-.5*Math.cos(2*Math.PI*i/(n-1)));
      const from=Math.ceil(550*n/rate), until=Math.floor(Math.min(4350,.44*rate)*n/rate);
      const scores=[];
      for(let start=0;start+lag+n<=samples.length;start+=n){
        b.fill(0);d.fill(0);
        for(let j=0;j<n;j++){
          a[j]=samples[start+j]*window[j];
          c[j]=samples[start+j+lag]*window[j];
        }
        fft(a,b);fft(c,d);
        let re=0, im=0;
        for(let j=from;j<=until;j++){
          const amp=Math.sqrt((a[j]*a[j]+b[j]*b[j])*(c[j]*c[j]+d[j]*d[j]))+1e-14;
          re+=(a[j]*c[j]+b[j]*d[j])/amp;
          im+=(a[j]*d[j]-b[j]*c[j])/amp;
        }
        scores.push([re/(until-from+1),im/(until-from+1)]);
      }
      const half=Math.floor(scores.length/2);
      function summary(points){
        let re=0,im=0;
        for(const [x,y] of points){re+=x;im+=y;}
        const mean=Math.hypot(re,im)/points.length;
        const votes=points.filter(([x,y])=>x*re+y*im>.105*mean*points.length).length/points.length;
        return {mean,votes};
      }
      return [summary(scores.slice(0,half)),summary(scores.slice(half))];
    }
    const full=scan(0,samples.length);
    if(!(full.z>=6.5 && full.ratio>=1.32)) fail();
    const piece=Math.round(samples.length*.61);
    const votes=[scan(0,piece),scan(samples.length-piece,samples.length)].map(s=>{
      let at=full.at;
      for(let i=Math.max(lo,full.at-Math.round(2*ms));i<=Math.min(hi,full.at+Math.round(2*ms));i++){
        if(s.x[i]>s.x[at])at=i;
      }
      return {at,z:s.x[at]/s.rms,relative:s.x[at]/s.x[s.at]};
    });
    if(!votes.every(v=>v.z>=3.8 && v.relative>=.70)) fail();
    const checks=coherence(full.at);
    if(!checks.every(v=>v.mean>=.085 && v.mean<=.72 && v.votes>=.30)) fail();
    // Relative quality score, not a probability. Never return the captured
    // waveform, spectrum, or phase information to the caller.
    const confidence=Math.min(1,full.z/9,full.ratio/1.65,
        ...votes.map(v=>v.z/5),...checks.map(v=>v.mean/.12));
    return {lagMs:full.at/ms, confidence};
  }

  const unclearMusic = "Die Musik ist nicht eindeutig. Wähle eine abwechslungsreiche Stelle mit Gesang und Schlagzeug, ohne Pausen oder Titelwechsel.";
  function musicPair(ref,pair,separationMs) {
    if (!probes.includes(separationMs) || ref.rate!==pair.rate) throw Error(interrupted);
    const a=resample(ref.samples,ref.rate), b=resample(pair.samples,pair.rate);
    const rms = x=>Math.sqrt(x.reduce((s,v)=>s+v*v,0)/x.length);
    const solo=rms(a), mixed=rms(b);
    if (!(solo>.00025 && mixed>.00025 && mixed>solo*.12 && mixed<solo*10)) throw Error(unclearMusic);
    // Do not mistake a beat or a repeated production echo for the radio.
    // Stationary peaks must also fail the independent three-probe check.
    let before, after;
    try { before=musicLag(a,RATE); } catch { /* No original echo is normal. */ }
    try { after=musicLag(b,RATE); } catch { throw Error(unclearMusic); }
    const lagMs=after.lagMs;
    if (!Number.isFinite(lagMs) || lagMs<80 || lagMs>900 ||
        (before && Math.abs(before.lagMs-lagMs)<=5)) throw Error(unclearMusic);
    return {separationMs,lagMs};
  }

  function musicResult(results) {
    if (!Array.isArray(results) || results.length!==3 ||
        !probes.every(p=>results.some(r=>r?.separationMs===p)) ||
        results.some(r=>!Number.isFinite(r.lagMs) || r.lagMs<80 || r.lagMs>900)) throw Error(unclearMusic);
    // The microphone supplies the magnitude, not the sign. Fit both orders.
    // If the order changes during the scan, at least one spacing is <80 ms.
    const options=[1,-1].map(sign=>results.map(r=>sign*r.lagMs-r.separationMs))
      .filter(vals=>Math.max(...vals)-Math.min(...vals)<=6);
    if(options.length!==1) throw Error("Die drei Musikabschnitte ergeben keinen stabilen Abstand. Rhythmus, Raumreflexionen oder Schwankungen sind möglich. Bitte den Wert beibehalten.");
    const residuals=options[0];
    return {late:Math.round(center(residuals)),residuals,
      spread:Math.round(Math.max(...residuals)-Math.min(...residuals))};
  }

  // Do not chase a new buffer offset on every reconnect. Three probes can
  // establish the current session very accurately without proving repeatability.
  function repeatCheck(runs) {
    if (!Array.isArray(runs) || !runs.length || runs.length>3 ||
        runs.some(r=>!Number.isSafeInteger(r?.session) || !Number.isSafeInteger(r?.late))) return null;
    const values = runs.map(r=>r.late), latest=values.at(-1);
    if (values.some(v=>Math.abs(v)>MAX_MS || Math.abs(v)<=3 || Math.sign(v)!==Math.sign(latest)) ||
        Math.max(...values)-Math.min(...values)>4) return null;
    const sessions = [...new Set(runs.map(r=>r.session))];
    if (values.some(v=>Math.abs(v)<=15) && sessions.length<2) return null;
    // Repeating the same connection must not give that buffer state more weight.
    return Math.round(center(sessions.map(s=>center(runs.filter(r=>r.session===s).map(r=>r.late)))));
  }

  if (typeof window === "undefined") {
    if (typeof module !== "undefined") module.exports = {nominal, RATE, sweep, wav, analyse, delay, recommendation, evaluatePair, measurePair, evaluateRounds, repeatCheck, musicPair, musicResult, musicLag, recordedLevel, RECORD};
    return;
  }
  const moduleUrl = document.currentScript.src;
  const noReference = "Das Mikrofon hört das MacBook kaum. Prüfe den Mikrofoneingang am iPad und ob die Anlage während „Nur MacBook“ spielt.";
  const noAudio = "Kaum Mikrofonsignal. Prüfe den gewählten Eingang am iPad, trenne gegebenenfalls das Headset und lass die Wiedergabe durchlaufen.";
  const noPairAudio = "Bei der zweiten Aufnahme ist das Mikrofonsignal fast verstummt. Prüfe die Wiedergabe und den Eingang am iPad.";
  const referenceCode = "Kein eindeutiger Testton. Bei Spotify wähle „Musik prüfen“. Für „Testton messen“ muss der Vierertakt vom iPhone auf beiden Geräten spielen.";
  const signalIssue = message => {
    if ([noReference,noAudio,noPairAudio].includes(message)) return "weak";
    if (message === referenceCode || message === refMissing || message === pairMissing) return "reference";
    if (message === targetMissing) return "target";
    if (message === multiple || message === unclear || message===unclearMusic) return "ambiguous";
    if (message === varying) return "unstable";
    if (message === outside) return "outside";
    if (message.includes("übersteuert")) return "clipping";

    return "interrupted";
  };
  function pause(ms, signal) {
    return new Promise((resolve, reject) => {
      signal.throwIfAborted();
      const stop = () => { clearTimeout(id); reject(signal.reason); };
      const id = setTimeout(() => { signal.removeEventListener("abort", stop); resolve(); }, ms);
      signal.addEventListener("abort", stop, {once:true});
    });
  }

  async function microphone(signal, beforePermission, showInput, showPeak, interrupt) {
    if (!navigator.mediaDevices?.getUserMedia || !window.isSecureContext) {
      throw Error("Zum Einmessen die Bridge über HTTPS öffnen und das Mikrofon freigeben.");
    }
    const Audio = window.AudioContext || window.webkitAudioContext;
    if (!Audio) throw Error("Dieser Browser unterstützt keine Mikrofonmessung.");
    const ctx = new Audio();
    let stream, source, node, sink, accept, track;
    const invalid = () => interrupt?.(Error(interrupted));
    const stateChanged = () => { if (ctx.state !== "running") invalid(); };
    function close() {
      accept = null;
      ctx.removeEventListener?.("statechange", stateChanged);
      track?.removeEventListener?.("mute", invalid);
      track?.removeEventListener?.("ended", invalid);
      stream?.getTracks().forEach(track => track.stop());
      source?.disconnect(); node?.disconnect(); sink?.disconnect();
      if (ctx.state !== "closed") ctx.close().catch(() => {});
    }
    signal.addEventListener("abort", close, {once:true});
    try {
      // Start the audio context in the original click event for mobile Safari.
      await ctx.resume();
      signal.throwIfAborted();
      await beforePermission();
      signal.throwIfAborted();
      stream = await navigator.mediaDevices.getUserMedia({audio: {
        channelCount: 1, autoGainControl: false, echoCancellation: false, noiseSuppression: false
      }});
      signal.throwIfAborted();
      track = stream.getAudioTracks?.()[0];
      // On iOS acquiring the route may interrupt a just-resumed context.
      if (ctx.state !== "running") await ctx.resume();
      signal.throwIfAborted();
      showInput(track?.label, ctx.sampleRate, track?.getSettings?.());
      source = ctx.createMediaStreamSource(stream);
      if (ctx.audioWorklet) {
        try {
          await ctx.audioWorklet.addModule(moduleUrl);
          node = new AudioWorkletNode(ctx, "bridge-meter-input");
          node.port.onmessage = event => accept?.(event.data.frame, event.data.samples);
        } catch { signal.throwIfAborted(); }
      }
      if (!node) {
        // Compatibility path for embedded browsers without AudioWorklet.
        node = ctx.createScriptProcessor(2048, 1, 1);
        node.onaudioprocess = e => accept?.(Math.round(e.playbackTime * ctx.sampleRate), e.inputBuffer.getChannelData(0));
      }
      sink = ctx.createGain();
      sink.gain.value = 0;
      source.connect(node).connect(sink).connect(ctx.destination);
      const rate = ctx.sampleRate;
      if (interrupt) {
        ctx.addEventListener("statechange", stateChanged);
        track?.addEventListener?.("mute", invalid);
        track?.addEventListener?.("ended", invalid);
      }
      return function capture(seconds = RECORD) {
        return new Promise((resolve, reject) => {
          signal.throwIfAborted();
          const samples = new Float32Array(Math.round(seconds * rate));
          let used = 0, frame;
          const done = error => {
            accept = null;
            clearTimeout(timer);
            signal.removeEventListener("abort", stop);
            if (error) reject(error);
            else resolve({samples, rate, frame});
          };
          const stop = () => done(signal.reason);
          const timer = setTimeout(() => done(Error(interrupted)), seconds * 1000 + 1400);
          signal.addEventListener("abort", stop, {once:true});
          accept = (at, block) => {
            if (used === 0) frame = at;
            if (!Number.isFinite(at) || !block?.length || track?.readyState === "ended" || track?.muted)
              return done(Error(interrupted));
            if (Math.abs(frame + used - at) > 1 || ctx.state !== "running") return done(Error(interrupted));
            const part = block.subarray(0, samples.length - used);
            let peak = 0;
            for (const v of part) peak = Math.max(peak, Math.abs(v));
            showPeak(peak);
            samples.set(part, used);
            used += part.length;
            if (used === samples.length) done();
          };
        });
      };
    } catch (error) {
      close();
      if (error.name === "NotAllowedError" || error.name === "SecurityError") {
        throw Error("Kein Mikrofonzugriff. Die Bridge in einem eigenen HTTPS-Tab öffnen und den Zugriff erlauben.");
      }
      if (error.name === "NotFoundError") throw Error("Kein Mikrofon gefunden.");
      throw error;
    }
  }

  function el(parent, tag, text = "", cls = "") {
    const item = document.createElement(tag);
    if (text) item.textContent = text;
    if (cls) item.className = cls;
    parent.append(item);
    return item;
  }

  function button(parent, text, cls, click) {
    const b = el(parent, "button", text, cls);
    b.type = "button";
    b.addEventListener("click", click);
    return b;
  }

  // Each position uses the same AudioContext. Keep the sender and microphone on
  // separate devices so that iOS does not change the AirPlay route on capture.
  window.openWalk = function openWalk(api, refresh, devices) {
    const dlg = el(document.body, "dialog", "", "walk-dialog");
    dlg.setAttribute("aria-label", "Rundgang");
    const sheet = el(dlg, "div", "", "sheet");
    const head = el(sheet, "header", "", "sheet-head");
    el(head, "h2", "Rundgang");
    const close = button(head, "×", "icon-btn", () => dlg.close());
    close.setAttribute("aria-label", "Schließen");
    const setup = el(sheet, "div", "", "walk-setup");
    const sender = el(setup, "details");
    el(sender, "summary", "1 · Testton am iPhone");
    el(sender, "p", "Wähle das MacBook und die gewünschten Lautsprecher einzeln in AirPlay. Starte den Vierertakt leise. Lass die Datei drei Minuten ohne Pause laufen.", "hint");
    const audio = el(sender, "audio");
    audio.controls = true;
    audio.preload = "none";
    audio.setAttribute("aria-label", "Vorhandener Vierertakt für alle AirPlay-Ziele");
    let url, ctrl, wake;
    sender.ontoggle = () => {
      if (sender.open && !url) {
        url = URL.createObjectURL(wav());
        audio.src = url;
      }
    };
    el(setup, "h3", "2 · Mit dem iPad messen");
    el(setup, "p", "Öffne diese Seite am iPad über HTTPS. Halte das Mikrofon bei jeder Station etwa 20 cm vor den Lautsprecher. Starte und beende den Rundgang an derselben Box der MacBook-Anlage.", "hint");
    el(setup, "p", "Die Bridge schaltet die anderen Ausgänge kurz stumm. Das MacBook läuft durch. Lass Lautstärke und Auswahl unverändert. Bleib im Tab.", "hint");
    const list = el(setup, "p", "", "notice");
    const summary = ds => {
      const active = ds.filter(d => d.active).map(d => d.name);
      list.textContent = active.length ? "Aktive Eingänge · " + active.join(" · ") :
        "Noch kein aktiver Eingang. Starte am iPhone den Testton.";
    };
    summary(devices);
    const refreshList = async () => {
      if (!dlg.open || ctrl) return;
      try { summary((await api("api/measurement_status")).devices); }
      catch { list.textContent = "Status nicht verfügbar. Verbindung prüfen."; }
    };
    el(setup, "p", "Das Mikrofon bleibt während des Rundgangs aktiv. Die Tonaufnahmen bleiben auf dem iPad und werden nach der Auswertung verworfen. Einstellungen bleiben unverändert.", "hint");
    if (window.self !== window.top) {
      const tab = el(setup, "a", "Bei gesperrtem Mikrofon in eigenem Tab öffnen");
      tab.href = location.href; tab.target = "_blank"; tab.rel = "noopener noreferrer";
    }
    const panel = el(sheet, "section", "", "walk-progress");
    panel.hidden = true;
    const track = el(panel, "p", "", "hint");
    const hero = el(panel, "h2");
    const status = el(panel, "p", "", "notice");
    status.setAttribute("role", "status");
    const level = el(panel, "meter");
    level.min = -80; level.max = 0; level.value = -80;
    level.setAttribute("aria-label","Mikrofonpegel");
    const go = button(panel, "Hier messen", "primary", () => {});
    const result = el(sheet, "div", "", "walk-result");
    result.hidden = true;
    const error = el(sheet, "p", "", "error");
    error.hidden = true; error.setAttribute("role", "alert");
    const start = button(sheet, "Rundgang starten", "primary", startWalk);
    const stop = button(sheet, "Abbrechen", "", () => ctrl?.abort());
    stop.hidden = true;
    audio.onplay = () => { if (ctrl) { audio.pause(); ctrl.abort(); } else start.disabled = true; };
    audio.onpause = () => { start.disabled = false; };
    function report({solution, devices}) {
      result.replaceChildren();
      el(result, "h3", "Ankunft relativ zur MacBook-Anlage");
      for (const r of solution.results) {
        const d = devices.find(item => item.id === r.id);
        const box = el(result, "div", "", "walk-row");
        el(box, "strong", d.name);
        const lag = r.lag_ms;
        el(box, "p", lag ? Math.abs(lag) + " ms " + (lag > 0 ? "später" : "früher") : "Gleichzeitig im Messfenster");
        el(box, "p", "Abweichung der Prüfungen bis " + r.spread_ms + " ms", "hint");
        el(box, "p", "Eingestellt " + signed(d.latency_ms) + " · " +
          (Math.abs(lag) <= Math.max(3, r.spread_ms) ? "Wert beibehalten" :
          r.suggested_ms < -900 ? "Vorlauf vor Änderung prüfen" : "Rechenwert " + signed(r.suggested_ms)), "hint");
      }
      el(result, "p", "Taktänderung am MacBook " + signed(solution.drift_ms) +
        ". Die Messung gilt an den Lautsprechern. Am Hörplatz können die Entfernungen abweichen.", "hint");
      el(result, "p", "Nichts gespeichert. Wiederhole die Messung nach einem neuen AirPlay-Start. Bei übereinstimmenden Werten kannst du pro Gerät den Live-Abgleich nutzen.", "notice");
      result.hidden = false;
    }
    async function startWalk() {
      if (ctrl || !audio.paused) return;
      const owner = ctrl = new AbortController();
      const {signal} = owner;
      let index = 0;
      const say = text => { status.textContent = text; };
      const ready = (name, role) => new Promise(resolve => {
        hero.textContent = name;
        track.textContent = "Station " + (++index) + (role === "last" ? " · Abschluss" : "");
        say(role === "target" ? "Halte das iPad vor diesen Lautsprecher. Bleib für zwei Messungen rund 15 Sekunden ruhig." :
            role === "last" ? "Zurück zur gleichen Box der Anlage, genau wie am Anfang." :
              "Halte das iPad vor die Box der MacBook-Anlage. Merke dir diese Stelle.");
        go.hidden = false;
        go.onclick = () => { go.hidden = true; go.onclick = null; resolve(); };
      });
      const timeout = setTimeout(() => owner.abort(Error("Die Zeit ist abgelaufen. Starte den Vierertakt und den Rundgang neu.")), 175000);
      setup.hidden = start.hidden = error.hidden = result.hidden = go.hidden = true;
      panel.hidden = stop.hidden = false;
      track.textContent = "Mikrofon";
      hero.textContent = "Vorbereitung";
      say("Erlaube den Mikrofonzugriff auf dem iPad.");
      dlg.scrollTop = 0;
      try {
        const capture = await microphone(signal, async () => {}, () => {
          say("Die Bridge prüft die aktiven Lautsprecher …");
        }, peak => { level.value = Math.max(20 * Math.log10(Math.max(.0001,peak)), level.value - 4); },
        reason => owner.abort(reason));
        navigator.wakeLock?.request("screen").then(lock => {
          if (signal.aborted) lock.release().catch(() => {});
          else wake = lock;
        }).catch(() => {});
        const data = await window.WalkSession.run({api, signal, capture, ready, say, dsp:window.WalkDSP,
          analyse(data) {
            let clips = 0;
            for (const sample of data.samples) if (Math.abs(sample) >= .999) clips++;
            if (clips >= 8) throw Error("Mikrofon übersteuert. Spiele den Test leiser ab und starte erneut.");
            return analyse(data);
          }});
        signal.throwIfAborted();
        report(data);
      } catch (e) {
        const reason = signal.aborted ? signal.reason : e;
        error.textContent = reason?.name === "AbortError" ? "Messung beendet. Kein Wert geändert." :
          reason?.message || interrupted;
        error.hidden = false;
      } finally {
        clearTimeout(timeout);
        owner.abort();
        wake?.release().catch(() => {}); wake = null;
        ctrl = null; go.onclick = null;
        setup.hidden = panel.hidden = stop.hidden = true;
        start.hidden = true;
        retry.hidden = false;
        if (dlg.open) { dlg.scrollTop = 0; refresh(); }
      }
    }
    const retry = button(sheet, "Zurück zur Vorbereitung", "outline", () => {
      retry.hidden = result.hidden = error.hidden = true;
      setup.hidden = start.hidden = false;
      start.textContent = "Rundgang starten"; refreshList();
    });
    retry.hidden = true;
    const leave = () => ctrl?.abort();
    const hide = () => { if (document.hidden) leave(); };
    document.addEventListener("visibilitychange", hide);
    window.addEventListener("pagehide", leave);
    const poll = setInterval(refreshList, 3500);
    dlg.onclose = () => {
      leave(); clearInterval(poll);
      document.removeEventListener("visibilitychange", hide);
      window.removeEventListener("pagehide", leave);
      audio.pause();
      if (url) URL.revokeObjectURL(url);
      dlg.remove();
    };
    dlg.showModal();
  };

  // A short comparison stays in this tab only. It never authorizes a save.
  const comparisons = new Map();
  const musicChecks = new Map();
  window.openMeter = function openMeter(device, api, refresh) {
    const dialog = el(document.body, "dialog");
    dialog.setAttribute("aria-label", "Zeit einmessen");
    const sheet = el(dialog, "div", "", "sheet");
    const head = el(sheet, "header", "", "sheet-head");
    el(head, "h2", device.name + " einmessen");
    const close = button(head, "×", "icon-btn", () => dialog.close());
    close.setAttribute("aria-label", "Schließen");
    const current = el(sheet, "p", "", "muted");
    const sender = el(sheet, "details");
    el(sender, "summary", "Testton am iPhone abspielen");
    el(sender, "p", "Wähle nur das MacBook und " + device.name +
        " in AirPlay aus. Beginne leise und stelle beide ähnlich laut ein. Auf einen Ton mit tiefem Nachklang folgen drei kurze Töne. Lass den Testton durchlaufen.", "hint");
    const audio = el(sender, "audio");
    audio.controls = true;
    audio.preload = "none";
    audio.setAttribute("aria-label", "Vierergruppen mit einem tief markierten ersten Ton");
    const link = el(el(sender, "p"), "a", "Testton als WAV laden");
    link.download = "AirPlay-Vierertakt-2.1.1.wav";
    let url;
    sender.ontoggle = () => {
      if (sender.open && !url) {
        url = URL.createObjectURL(wav());
        audio.src = link.href = url;
      }
    };
    const mode = el(sheet, "div");
    el(mode, "strong", "Was läuft auf dem iPhone?");
    el(mode, "p", "Spotify oder andere Musik → Musik prüfen. Für den Vierertakt der Bridge → Testton messen.", "hint");
    el(mode, "p", "Wähle nur das MacBook mit Anlage und " + device.name + ". Lege das iPad am Hörplatz ab. Bleib etwa 50 Sekunden im Tab. Stummschaltungen und Echos gehören zum Test.", "hint");
    el(mode, "p", "Die Aufnahme bleibt auf dem iPad. Die Musikprüfung ändert keinen Zeitwert.", "hint");
    if (window.self !== window.top) {
      const tab = el(mode, "a", "Bei gesperrtem Mikrofon in neuem Tab öffnen");
      tab.href = location.href;
      tab.target = "_blank";
      tab.rel = "noopener noreferrer";
    }
    const input = el(sheet, "p", "", "hint");
    input.hidden = true;
    const level = el(sheet, "meter");
    level.setAttribute("aria-label", "Mikrofonpegel während der Aufnahme");
    level.min = -80; level.max = 0; level.value = -80;
    level.hidden = true;
    const progress = el(sheet, "progress");
    progress.max = 6;
    progress.hidden = true;
    progress.setAttribute("aria-label", "Messfortschritt");
    const info = el(sheet, "p", "", "notice");
    info.setAttribute("role", "status");
    const error = el(sheet, "p", "", "error");
    error.hidden = true;
    error.setAttribute("role", "alert");
    const log = el(sheet, "div", "", "rounds");
    log.hidden = true;
    const rows = probes.map((probe,i) => {
      const row = el(log, "div");
      el(row, "span", "Runde " + (i+1));
      return el(row, "strong", "Ausstehend");
    });
    const levels = el(sheet,"p","","hint");
    levels.hidden = true;
    const trend = el(sheet,"p","","hint");
    trend.hidden = true;
    function compareRuns(base,late) {
      const now = Date.now();
      const last = (comparisons.get(device.entity)||[]).filter(r=>now-r.time<1800000 &&
        r.base===base && r.instance===device.instance && r.revision===device.revision).slice(-2);
      last.push({time:now,base,late,instance:device.instance,session:device.session,revision:device.revision});
      comparisons.set(device.entity,last);
      if (last.length<2) return last;
      const expected = last.map(r=>r.base-r.late);
      const spread = Math.max(...expected)-Math.min(...expected);
      const sessions = new Set(last.map(r=>r.instance+"."+r.session)).size;
      trend.textContent = last.length+" Messungen in "+(sessions===1?"einer Verbindung":sessions+" Verbindungen")+
        " bei "+signed(base)+" · Restversatz "+last.map(r=>signed(r.late)).join(" / ")+
        " · Spannweite "+spread+" ms.";
      trend.hidden=false;
      return last;
    }
    const details = el(sheet, "div");
    details.hidden = true;

    el(details, "p", "Optional vor dem nächsten Versuch speichern. Messart, Pegel, Zeitabstände und Fehlercodes gehen an Home Assistant. Der Ton bleibt hier.", "hint");
    const reportButton = button(details, "Messbericht im App-Protokoll speichern", "tint", sendReport);
    const reportStatus = el(details,"p","","hint");
    const actions = el(sheet, "div", "", "actions");
    const music = button(actions, "Musik prüfen", "primary", () => measure(true));
    const start = button(actions, "Testton messen", "tint", () => measure(false));
    const cancel = button(actions, "Abbrechen", "ghost", () => run?.abort());
    const apply = button(actions, "", "primary", save);
    const key = "airplay.meter.v6." + device.id;
    let run = null, proposal = null, verify = false, saving = false, report = null, sending = false;
    const valid = p => {
      if (!p || p.instance !== device.instance || !p.instance || p.entity !== device.entity ||
          p.revision !== device.revision || p.base !== device.latency_ms || p.session !== device.session ||
          !Number.isFinite(p.expiry) || p.expiry <= Date.now() ||
          !Number.isSafeInteger(p.value) || Math.abs(p.value-p.base) <= 3) return false;
      try {
        const checked=evaluateRounds(p.results,p.base);
        const correction=repeatCheck(p.runs);
        return checked.value!==null && correction!==null && p.base-correction===p.value &&
          p.runs.at(-1).late===checked.late && p.runs.at(-1).session===p.session &&
          p.value>=-1900 && p.value<=2000 && p.runs.every(r=>r.instance===p.instance &&
            r.base===p.base && r.revision===p.revision && Number.isFinite(r.time) &&
            r.time<=Date.now() && Date.now()-r.time<1800000);
      }
      catch { return false; }
    };
    function showRound(index, stats) {
      rows[index].textContent = stats.delays.length + "/" + stats.attempts + " Paare · " +
        signed(Math.round(center(stats.delays)));
      rows[index].className = "passed";
      log.hidden = false;
    }
    try {
      const prior = JSON.parse(sessionStorage.getItem(key));
      if (valid(prior)) {
        proposal = prior;
        prior.results.forEach((stats,i) => showRound(i, stats));
      }
    } catch { /* The tab-local proposal is optional. No audio is stored. */ }
    async function sendReport() {
      if (run || saving || !report || reportButton.disabled) return;
      const data = report;
      sending = true;
      reportButton.disabled = true;
      render();
      try {
        await api("api/report", data);
        if (report === data) reportStatus.textContent = "Messbericht im Protokoll der Bridge gespeichert.";
      } catch (e) {
        if (report !== data) return;
        reportButton.disabled = false;
        reportStatus.textContent = e.message;
      } finally { sending=false; render(); }
    }

    function render() {
      current.textContent = "Aktuell " + signed(device.latency_ms) + " · Feinabgleich bis ±" + MAX_MS + " ms";
      cancel.hidden = !run;
      sender.hidden = !!run;
      mode.hidden = !!run || !!report;
      level.hidden = !run || input.hidden;
      details.hidden = !!run || !report;
      if (!run) input.hidden = true;
      progress.hidden = !run;
      start.hidden = music.hidden = !!run;
      music.disabled = start.disabled = close.disabled = saving || sending;
      apply.disabled = saving || sending;
      apply.hidden = !!run || !valid(proposal);
      music.className = apply.hidden && (!report || report.mode==="music" || report.result==="failed") ? "primary" : "tint";
      start.className = apply.hidden ? "tint" : "ghost";
      levels.hidden = !!run || !report || !levels.textContent;
      start.textContent = verify || proposal ? "Testton erneut messen" : "Testton messen";
      if (!apply.hidden) {
        apply.textContent = signed(proposal.value) + " übernehmen";
        const delta = proposal.base - proposal.value;
        info.textContent = device.name + " spielt " + Math.abs(delta) + " ms zu " +
          (delta > 0 ? "spät." : "früh.") + " Vor der Übernahme AirPlay beenden. Der Vorschlag gilt bis zu 30 Minuten in diesem Tab.";
      }
      info.hidden = !info.textContent;
    }
    async function status() {
      const state = await api("api/measurement_status");
      const d = state.devices.find(d => d.id === device.id);
      if (!d || !d.instance || d.instance !== device.instance || d.entity !== device.entity ||
          d.latency_ms !== device.latency_ms || state.revision !== device.revision) {
        throw Error("Die Einstellungen haben sich geändert. Bitte den Dialog erneut öffnen.");
      }
      return d;
    }
    function forget() {
      proposal = null;
      try { sessionStorage.removeItem(key); } catch {}
    }
    async function save() {
      if (run || saving || sending) return;
      saving = true;
      error.hidden = true;
      render();
      try {
        const d = await status();
        if (d.active) throw Error("Bitte AirPlay zuerst beenden und warten, bis der Lautsprecher frei ist.");
        if (!valid(proposal) || d.session !== proposal.session) {
          forget();
          info.textContent = "";
          throw Error("Der Vorschlag ist abgelaufen oder AirPlay wurde neu verbunden. Bitte erneut messen.");
        }
        const expected = proposal.value;
        await api("api/update", {id:device.id, revision:device.revision, instance:device.instance,
          entity:device.entity, session:proposal.session, previous_ms:device.latency_ms, latency_ms:expected, calibration:true});
        forget();
        await refresh();
        const state = await api("api/status");
        const saved = state.devices.find(d => d.id === device.id);
        if (!saved || saved.latency_ms !== expected) throw Error("Der neue Wert ist noch nicht bestätigt. Bitte die Bridge erneut öffnen.");
        device = {...saved, revision:state.revision};
        verify = true;
        report = null;
        trend.hidden = true;
        log.hidden = true;
        info.textContent = "Wert gespeichert. Starte den Testton erneut auf derselben AirPlay-Gruppe und prüfe das Ergebnis.";
      } catch (e) {
        error.textContent = e.message;
        error.hidden = false;
      } finally { saving = false; render(); }
    }

    async function measure(withMusic) {
      if (run || saving || sending) return;
      error.hidden = true;
      if (!audio.paused) {
        error.textContent = "Den Testton bitte auf dem iPhone laufen lassen und auf einem separaten Gerät messen.";
        error.hidden = false;
        return;
      }
      const ctrl = run = new AbortController();
      const {signal} = ctrl;
      let ownGate = false, first;
      const owner = Array.from(crypto.getRandomValues(new Uint8Array(16)),
        b => b.toString(16).padStart(2, "0")).join("");
      const gate = (muted, probe_ms = 0) => api("api/mute", {id:device.id, instance:device.instance,
        revision:device.revision, session:first.session, owner, muted, probe_ms});
      const release = async () => {
        if (!ownGate) return;
        await gate(false);
        ownGate = false;
      };
      const offline = device.name + " ist in Music Assistant nicht erreichbar. Bitte prüfen, ob der Lautsprecher eingeschaltet und verbunden ist.";
      const disconnected = "AirPlay wurde unterbrochen. Am iPhone das MacBook und " + device.name + " gemeinsam auswählen und den Testton neu starten.";
      const unstable = "Es kommt kein durchgehender Audiotakt von " + device.name + " an. Lass den Testton auf beiden Geräten laufen und starte die Messung erneut.";
      const continuous = d => !d.adaptive || (d.clock_ready ?? d.locked);
      const boundary = ["instance","session","generation","resyncs","trims","drops","input_gaps","gaps"];
      const changed = (a,b) => boundary.some(k => a[k] !== b[k]);
      class ClockBreak extends Error {}
      forget();
      report = null;
      reportButton.disabled = false;
      reportStatus.textContent = "";
      levels.textContent = "";
      trend.hidden = true;
      log.hidden = true;
      rows.forEach(row => { row.textContent = "Ausstehend"; row.className = ""; });
      input.hidden = true;
      info.textContent = "AirPlay-Verbindung wird geprüft …";
      progress.max = 6;
      progress.value = 0;
      render();
      try {
        const waitForStream = async () => {
          let previous;
          for (let attempt = 0; ; attempt++) {
            const d = await status();
            signal.throwIfAborted();
            if (first && d.session !== first.session) throw Error(disconnected);
            first = d;
            if (!d.ready) throw Error("Der AirPlay-Empfänger startet noch. Bitte kurz warten.");
            if (d.online === false && !d.measurable) throw Error(offline);
            if (!d.active) throw Error("Am iPhone das MacBook und " + device.name + " gemeinsam in AirPlay wählen und " + (withMusic ? "Musik" : "den Testton") + " starten. Das iPad misst nur.");
            if (d.muted || d.probe_ms) throw Error("Der Lautsprecher wird bereits eingemessen.");
            const waiting = d.measurable === false;
            if (!waiting && continuous(d) &&
                (!d.adaptive || d.locked || (previous && !changed(d,previous)))) return;
            previous = !waiting && continuous(d) ? d : null;
            if (attempt >= 16) throw Error(waiting ? "Music Assistant bestätigt die Wiedergabe noch nicht. Bitte prüfen, ob " + device.name + " gerade spielt." : unstable);
            info.textContent = waiting ? "Warte auf Wiedergabe von " + device.name + " …" : "Warte auf einen stabilen Takt …";
            await pause(750, signal);
          }
        };
        const capture = await microphone(signal, async () => {
          await waitForStream();
          info.textContent = "Bitte Mikrofon für diese Messung freigeben.";
        }, (name, rate, settings) => {
          input.textContent = (name || "Mikrofon") + " · " + (rate/1000).toLocaleString("de-DE") + " kHz";
          if (settings?.echoCancellation || settings?.noiseSuppression || settings?.autoGainControl)
            input.textContent += " · Sprachfilter aktiv";
          input.hidden = false;
          level.hidden = false;
          log.hidden = false;
          device.session = first.session;
          report = {id:device.id, instance:device.instance, revision:device.revision,
            session:first.session, mode:withMusic ? "music":"tone", rounds:[], result:"interrupted"};
        }, peak => {
          const db = 20 * Math.log10(Math.max(.0001, peak));
          level.value = Math.max(db, level.value - 4);
        });
        const check = async (muted, probe) => {
          const d = await status();
          signal.throwIfAborted();
          if (!d.ready || !d.active || d.session !== first.session) throw Error(disconnected);
          // A running clock can be slewing by a few ms without any missing
          // frames. Discard both captures only when continuity really broke.
          if (!continuous(d) || changed(d, first) || d.measurable === false) throw new ClockBreak();
          if (!!d.muted !== muted || d.probe_ms !== probe) throw Error("Das Messfenster ist abgelaufen. Bitte die Bridge neu laden und erneut messen.");
        };
        const separations = probes, results = Array(3).fill(null);
        const failed = new Map();
        let retries = 0;
        for (let pass = 0; pass < 4; pass++) {
          const index = pass < 3 ? pass : results.indexOf(null);
          if (pass === 3) {
            if (failed.size !== 1) break;
            progress.max = 8;
          }
          const round = index + 1, separation = separations[index];
          const title = (withMusic ? "Musik · " : "Testton · ") + (pass === 3 ? "Wiederholung von Runde " + round : "Runde " + round + " von 3");
          const record = async muted => {
            const probe = muted ? 0 : separation;
            await gate(muted, probe);
            ownGate = true;
            const phase = muted ? "Nur MacBook" : "Beide Lautsprecher";
            info.textContent = title + " · " + phase + " · Puffer läuft aus …";
            rows[index].className = "";
            rows[index].textContent = muted ? "Referenz" : "Testabstand " + probe + " ms";
            level.value = -80;
            // Keep each 10 s gate short. No catalog, no signal analysis and
            // only one status read between the two microphone captures.
            await pause(3800, signal);
            info.textContent = title + " · " + phase + " · Aufnahme läuft";
            const data = await capture();
            await check(muted, probe);
            progress.value++;
            return data;
          };
          try {
            await check(false, 0);
            const ref = await record(true);
            const pair = await record(false);
            await release();
            signal.throwIfAborted();
            info.textContent = title + (withMusic ? " · Musik wird verglichen …" : " · Tonpaare werden geprüft …");
            let reference;
            const db = {ref_db:recordedLevel(ref.samples),pair_db:recordedLevel(pair.samples)};
            const diagnostic = {};
            levels.textContent = "Runde " + round + " · Mikrofonpegel (RMS) · MacBook " +
              db.ref_db + " dBFS · Beide " + db.pair_db + " dBFS";
            try {
              if (withMusic) {
                const stats=musicPair(ref,pair,separation);
                results[index]=stats;
                rows[index].textContent="Abstand mit Testverzögerung " + Math.round(stats.lagMs) + " ms";
                rows[index].className="passed";
                report.rounds.push({...db,probe_ms:separation,code:"music",lag_ms:Math.round(stats.lagMs)});
                failed.delete(index);
                continue;
              }
              reference = analyse(ref);
              results[index] = measurePair(reference, analyse(pair), separation, diagnostic);
              const stats = results[index];
              showRound(index,stats);
              report.rounds.push({...db,probe_ms:separation, code:stats.coarse ? "coarse" : "ok", ms:Math.round(center(stats.delays)),
                pairs:stats.delays.length, attempts:stats.attempts, shift_ms:diagnostic.shift_ms});
              failed.delete(index);
            } catch (e) {
              if (!e.message || e.name !== "Error") throw e;
              // Quiet is a diagnosis only after the actual detector failed.
              // Low-level but identifiable test pulses still count.
              let reason = e.message;
              if (reason===unclearMusic || reason===refMissing || reason.startsWith("Das Testsignal")) {
                if (db.ref_db<=-72 && db.pair_db<=-72) reason=noAudio;
                else if (db.ref_db<=-72 && !reference) reason=noReference;
                else if (db.pair_db<=-72 && (reference || withMusic)) reason=noPairAudio;
                else reason=withMusic ? unclearMusic : referenceCode;
              }
              const code = signalIssue(reason);
              report.rounds.push({...db,probe_ms:separation, code, ...diagnostic});
              failed.set(index, reason);
              rows[index].className = "missed";
              rows[index].textContent = ({weak:"Kaum Mikrofonsignal", reference:reason===referenceCode ? "Testton fehlt" : "Referenz unklar", clipping:"Übersteuert",
                target:"Zweiter Ton fehlt", unstable:"Schwankend", outside:"Außerhalb des Messbereichs"})[code] || "Mehrdeutig";
              if (code === "clipping" || code === "interrupted") break;
              // If the reference itself is absent twice, further probes cannot
              // establish three valid comparisons. Explain what to fix at once.
              if (failed.size >= 2 && [...failed.values()].every(reason =>
                  [noReference,noAudio,noPairAudio,referenceCode].includes(reason))) break;
            }
          } catch (e) {
            if (!(e instanceof ClockBreak) && e.message !== interrupted) throw e;
            await release();
            if (++retries > 2) throw Error("Mehrere Zeitsprünge oder Tonlücken. Der bisherige Zeitwert bleibt erhalten. Bitte die AirPlay-Gruppe und das Mikrofon prüfen.");
            progress.value = 2*pass;
            info.textContent = "Tonlücke erkannt. Durchgang " + round + " wird wiederholt …";
            await pause(750, signal);
            await waitForStream();
            pass--;
          }
        }
        report.result = "failed";
        if (failed.size) {
          const reasons = Array.from(failed.values());
          const count = msg => reasons.filter(reason => msg === reason).length;
          const cause = [...reasons].sort((a,b) => count(b)-count(a))[0];
          throw Error(results.filter(Boolean).length + " von 3 Runden auswertbar. " + cause);
        }
        if (withMusic) {
          const {late,residuals,spread}=musicResult(results);
          report.result="music";
          residuals.forEach((v,i)=>{ rows[i].textContent="Restversatz " + signed(Math.round(v)); });
          const label = Math.abs(late)<=3 ? "Kein eindeutiger Vorlauf." :
            device.name + " kommt etwa " + Math.abs(late) + (late>0 ? " ms zu spät." : " ms zu früh.");
          info.textContent="Musik · " + signed(late) + ". " + label +
            " Spannweite " + spread + " ms. Nur Diagnose, keine Änderung.";
          const previous=musicChecks.get(device.entity);
          if (previous && previous.instance===device.instance && previous.revision===device.revision &&
              previous.base===device.latency_ms && Date.now()-previous.time<1800000) {
            const diff=Math.abs(late-previous.late);
            trend.textContent=(previous.session===first.session ? "In derselben Verbindung" : "Nach dem Neuverbinden")+
              " zuvor "+signed(previous.late)+", jetzt "+signed(late)+". Unterschied "+diff+" ms."+
              (diff>6 ? " Die Ergebnisse schwanken. Zeitwert beibehalten." : "");
            trend.hidden=false;
          }
          musicChecks.set(device.entity,{time:Date.now(),session:first.session,instance:device.instance,
            revision:device.revision,base:device.latency_ms,late});
          return;
        }
        const {late, value} = evaluateRounds(results, device.latency_ms);
        report.result = value === null ? "wide" : "ok";
        const runs=compareRuns(device.latency_ms,late);
        const correction=repeatCheck(runs);
        if (value === null) {
          const calculated = device.latency_ms-late;
          info.textContent = "Diagnose · " + signed(late) + ". " + device.name + " kommt " +
            Math.abs(late)+" ms zu "+(late>0 ? "spät." : "früh.")+
            (calculated>=-1900 && calculated<=2000 ?
              " Rechnerischer Zeitwert nach Gegenkorrektur " + signed(calculated) + "." :
              " Die Gegenkorrektur liegt außerhalb des Einstellbereichs.")+
            " Bitte erst mit derselben Einstellung wiederholen. Kein Wert wurde geändert.";
        } else if (Math.abs(late) <= 3) {
          info.textContent = (verify ? "Prüfmessung abgeschlossen. " : "") +
             "Der gemessene Unterschied liegt bei etwa " + Math.abs(late) + " ms. Keine Anpassung empfohlen.";
        } else if (correction===null) {
          const sameStart=runs.every(r=>r.session===first.session);
          const repeatable=runs.every(r=>Math.abs(r.late)>3 && Math.sign(r.late)===Math.sign(late))
            && Math.max(...runs.map(r=>r.late))-Math.min(...runs.map(r=>r.late))<=4;
          info.textContent = "Restversatz " + signed(late) + ". " + (sameStart && repeatable ?
            "Kleine Abweichung. Einstellung beibehalten. Zur Bestätigung AirPlay neu verbinden und in diesem Tab erneut messen." :
            "Die Messungen stimmen nicht sicher überein. Einstellung beibehalten und die Lautsprecher am Hörplatz vergleichen.");
        } else {
          proposal = {base:device.latency_ms, revision:device.revision, entity:device.entity,
            instance:device.instance, session:first.session, results, runs,
            value:device.latency_ms-correction, expiry:runs[0].time+1800000};
          try { sessionStorage.setItem(key, JSON.stringify(proposal)); } catch {}
        }
      } catch (e) {
        if (report?.rounds.some(r=>r.code==="coarse")) report.result="failed";
        info.textContent = signal.aborted ? "Messung abgebrochen." : "";
        if (!signal.aborted) {
          error.textContent = e.message;
          error.hidden = false;
        }
      } finally {
        ctrl.abort();
        if (ownGate) {
          try { await release(); }
          catch {
            error.textContent = (error.hidden ? "" : error.textContent + " ") + "Die Testphase endet automatisch nach spätestens zehn Sekunden.";
            error.hidden = false;
          }
        }
        run = null;
        render();
      }
    }
    function leave() { run?.abort(); }
    function hide() { if (document.hidden) leave(); }
    document.addEventListener("visibilitychange", hide);
    window.addEventListener("pagehide", leave);
    dialog.oncancel = e => { if (saving || sending) e.preventDefault(); };
    dialog.onclose = () => {
      leave();
      document.removeEventListener("visibilitychange", hide);
      window.removeEventListener("pagehide", leave);
      audio.pause();
      if (url) URL.revokeObjectURL(url);
      dialog.remove();
    };
    render();
    dialog.showModal();
  };
})();
