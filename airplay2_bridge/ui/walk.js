/* A single continuous iPad sample clock. Stamps retain no audio or callbacks. */
(() => {
  'use strict';
  const RATE = 12000, MS = RATE / 1000;
  const shifts = [0,0,20,80,160,60,200,180,120,0,120,220,180,100,140];
  const cycle = shifts.length * RATE;
  const mod = (x, n) => ((x % n) + n) % n;
  const wrap = x => mod(x + cycle / 2, cycle) - cycle / 2;
  const nominal = k => k * RATE + shifts[mod(k, shifts.length)] * MS;
  const median = values => {
    const a = [...values].sort((a, b) => a - b);
    return (a[(a.length - 1) >> 1] + a[a.length >> 1]) / 2;
  };
  const unclear = 'Mehrere Tonwege sind ähnlich laut. Halte das iPad näher an den Lautsprecher und miss erneut.';
  const missing = 'Die Tonfolge ist nicht eindeutig. Halte das iPad ruhig und näher an den Lautsprecher.';
  const broken = 'Die Zeitfolge des Rundgangs ist unterbrochen. Starte die Messung erneut.';
  const unstable = 'Der Takt hat sich zu stark verändert. Lass die Testdatei ohne Pause durchlaufen und kehre zum selben Punkt am MacBook zurück.';

  function stamp(analysis) {
    const {env, start, peak, rms, marked} = analysis || {};
    if (!Number.isFinite(start) || start < 0 || !env || env.length < 4 * RATE ||
        env.length > 7 * RATE || !Number.isInteger(peak) || !Number.isFinite(rms) ||
        rms < 0 || !(env[peak] > Math.max(.0001, 8 * rms))) throw Error(missing);

    // Discard the edges where a neighbouring partial sweep can dominate.
    // Suppress correlation sidelobes within 1.5 ms of a stronger peak.
    const peaks = [], edge = 8 * MS;
    const floor = Math.max(.14 * env[peak], 4 * rms);
    for (let i = 0; i < env.length; i++) {
      if (!Number.isFinite(env[i]) || env[i] < 0) throw Error(broken);
      if (i < edge || i >= env.length - edge || env[i] < floor ||
          env[i] <= env[i-1] || env[i] < env[i+1]) continue;
      let best = i;
      for (let j = i - 18; j <= i + 18; j++) if (env[j] > env[best]) best = j;
      if (best === i) peaks.push(i);
      if (peaks.length > 128) throw Error(unclear);
    }
    if (peaks.length < 4) throw Error(missing);
    const pivot = peaks.reduce((a, b) => env[a] >= env[b] ? a : b);
    const strong = peaks.filter(i => env[i] >= Math.max(.38 * env[pivot], 6 * rms));
    const patterns = [];
    for (let p = 0; p < shifts.length; p++) {
      const path = [];
      for (let k = p - 7; k <= p + 7; k++) {
        const expected = pivot + nominal(k) - nominal(p);
        const found = strong.filter(i => Math.abs(i - expected) <= 3 * MS);
        if (found.length > 1) { path.length = 0; break; }
        if (found.length) path.push({i: found[0], k});
        else if (expected >= edge + 3 * MS && expected < env.length - edge - 3 * MS) {
          // A missing interior pulse could be a dropout or a changed source.
          path.length = 0;
          break;
        }
      }
      if (path.length >= 4) patterns.push(path);
    }
    if (patterns.length !== 1) throw Error(patterns.length ? unclear : missing);
    const path = patterns[0];
    const level = median(path.map(({i}) => env[i]));
    const others = peaks.filter(i => !path.some(hit => hit.i === i));
    if (others.some(i => env[i] > .50 * level)) throw Error(unclear);
    // A weak but recurring precursor can make a loud room reflection look
    // like the direct arrival. Do not silently use that reflection instead.
    const early = path.filter(({i}) => others.some(j => j < i && i-j < 80 * MS && env[j] > .22 * env[i]));
    if (early.length >= 2) throw Error(unclear);

    const offsets = path.map(({i, k}) => i - nominal(k));
    const spread = (Math.max(...offsets) - Math.min(...offsets)) / MS;
    if (spread > 2.5) throw Error('Die Tonabstände schwanken. Halte das iPad still und wiederhole die Messung.');
    const origin = start + median(offsets);
    const phase = mod(origin, cycle);
    // A marker, if heard, also identifies which of the four 15 s cycles
    // contains this pulse. Move its index into the same epoch as phase.
    const turns = Math.round((origin - phase) / cycle);
    const marks = new Set();
    if (typeof marked === 'function') {
      for (const {i, k} of path) if (marked(i)) marks.add(mod(k + turns * shifts.length, 4));
    }
    if (marks.size > 1) throw Error('Die tiefen Markierungen widersprechen sich. Prüfe die Testdatei.');
    return {start, length: env.length, at: start + median(path.map(h => h.i)),
      phase, hits: path.length, spread_ms: spread, marker: marks.size ? [...marks][0] : null};
  }

  function solve(firstMac, targets, lastMac) {
    if (!Array.isArray(targets) || !targets.length) throw Error(broken);
    const stamps = [firstMac, ...targets.flatMap(t => [t?.normal, t?.shifted]), lastMac];
    let end = 0;
    for (const s of stamps) {
      if (!s || ![s.start, s.length, s.at, s.phase, s.spread_ms].every(Number.isFinite) ||
          s.start < end || s.length < 4 * RATE || s.length > 7 * RATE ||
          s.at < s.start || s.at >= s.start + s.length || s.phase < 0 || s.phase >= cycle ||
          !Number.isInteger(s.hits) || s.hits < 4 || s.spread_ms < 0 || s.spread_ms > 2.5 ||
          (s.marker !== null && (!Number.isInteger(s.marker) || s.marker < 0 || s.marker > 3))) throw Error(broken);
      end = s.start + s.length;
    }
    const elapsed = lastMac.at - firstMac.at;
    const drift = wrap(lastMac.phase - firstMac.phase);
    if (elapsed > 180 * RATE || Math.abs(drift) > 25 * MS || Math.abs(drift / elapsed) > .00018) throw Error(unstable);

    let marker = null;
    function residual(s) {
      // Interpolate in sample time. Unwrap the phase relative to this
      // prediction, never by comparing the raw positions within each clip.
      const predicted = firstMac.phase + drift * (s.at - firstMac.at) / elapsed;
      const distance = s.phase - predicted;
      const delta = wrap(distance);
      if (s.marker !== null) {
        const turn = Math.round((distance - delta) / cycle);
        const value = mod(s.marker + turn * shifts.length, 4);
        if (marker !== null && value !== marker) throw Error('Die Testdatei ist gesprungen oder wurde neu gestartet.');
        marker = value;
      }
      return delta / MS;
    }
    residual(firstMac);
    residual(lastMac);
    const ids = new Set();
    const results = targets.map(({id, normal, shifted, probe_ms, latency_ms}) => {
      if (typeof id !== 'string' || !id || ids.has(id) || ![420, 450, 480].includes(probe_ms) ||
          !Number.isInteger(latency_ms) || latency_ms < -1900 || latency_ms > 2000) throw Error(broken);
      ids.add(id);
      const a = residual(normal), b = residual(shifted) - probe_ms;
      const spread = Math.max(Math.abs(a - b), normal.spread_ms, shifted.spread_ms);
      if (spread > 4) throw Error('Der Ton folgt der Prüfverzögerung nicht eindeutig. Prüfe den gewählten Lautsprecher und bleibe bei beiden Aufnahmen am selben Ort.');
      if (Math.max(Math.abs(a), Math.abs(b)) > 1500) throw Error('Der Versatz ist größer als 1,5 Sekunden. Prüfe die Wiedergabewege.');
      const lag_ms = Math.round((a + b) / 2) || 0;
      const suggested_ms = latency_ms - lag_ms;
      if (suggested_ms < -1900 || suggested_ms > 2000) throw Error('Die Korrektur liegt außerhalb des einstellbaren Zeitbereichs.');
      return {id, lag_ms, spread_ms: Math.ceil(spread), suggested_ms};
    });
    return {drift_ms: Math.round(drift / MS) || 0, results};
  }

  const api = {stamp, solve};
  if (typeof window !== 'undefined') window.WalkDSP = api;
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
})();
