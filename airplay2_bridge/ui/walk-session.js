/* One continuous microphone clock, separate ten-second gates for each position. */
(() => {
  "use strict";
  const PROBE = 450;
  const identity = ["instance", "session", "entity", "output_entity", "latency_ms",
    "requested_ms", "stream_type", "adaptive", "route_stamp", "volume_pct"];
  const counters = ["generation", "resyncs", "trims", "drops", "input_gaps", "gaps"];
  const expired = "Das Messfenster ist abgelaufen. Bitte erneut messen.";
  const changed = "Die AirPlay-Auswahl oder die Einstellungen haben sich geändert. Bitte neu messen.";
  const busy = "Es läuft schon eine Messung oder ein Hörvergleich. Bitte zuerst beenden.";

  async function run({api, signal, capture, ready, say, dsp, analyse}) {
    let devices, revision, previousEnd, rate;
    // The UI forwards pagehide and visibility changes through this same signal.
    // Bound a whole phase, including network delays, to less than the server lease.
    function wait(promise, deadline) {
      return new Promise((resolve, reject) => {
        let timer;
        const stop = () => finish(reject, signal.reason);
        function finish(callback, value) {
          clearTimeout(timer);
          signal.removeEventListener("abort", stop);
          callback(value);
        }
        signal.addEventListener("abort", stop, {once:true});
        if (deadline) timer = setTimeout(() => finish(reject, Error(expired)), deadline - performance.now());
        Promise.resolve(promise).then(
          value => deadline && performance.now() >= deadline ? finish(reject, Error(expired)) : finish(resolve, value),
          error => finish(reject, error));
        if (signal.aborted) stop();
      });
    }

    async function check(phase, deadline) {
      signal.throwIfAborted();
      const state = await wait(api("api/measurement_status"), deadline);
      signal.throwIfAborted();
      const active = state.devices.filter(d => d.active);
      if (!devices) {
        if (active.length < 1 || active.length > 4)
          throw Error("Am iPhone das MacBook und ein bis vier Bridge-Lautsprecher auswählen und den Testton starten.");
        revision = state.revision;
        devices = active.map(d => ({...d}));
      }
      if (state.revision !== revision || active.length !== devices.length ||
          new Set(active.map(d => d.id)).size !== active.length) throw Error(changed);
      const outputs = new Set();
      for (const original of devices) {
        const d = active.find(item => item.id === original.id);
        if (!d || !d.instance || identity.some(k => original[k] !== d[k])) throw Error(changed);
        const output = d.output_entity || d.entity;
        if (!d.entity || d.grouped || outputs.has(output))
          throw Error("Bitte die Lautsprecher in Music Assistant einzeln und ohne Gruppe verwenden.");
        outputs.add(output);
        if (d.route_changed || d.latency_reset || d.latency_ignored)
          throw Error(d.name + " hat keinen bestätigten Zeitversatz. Bitte den Vorlauf prüfen.");
        if (!d.ready || !d.measurable || d.online === false || d.route_ready === false ||
            (d.adaptive && !(d.clock_ready ?? d.locked)) || counters.some(k => original[k] !== d[k]))
          throw Error("Die Wiedergabe von " + d.name + " ist nicht durchgehend stabil. Bitte neu messen.");
        if (d.listening || d.listen_ms) throw Error(busy);
        const expected = phase?.get(d.id);
        if (!!d.muted !== (expected === 0) || d.probe_ms !== (expected || 0))
          throw Error(expected === undefined ? busy : expired);
      }
    }

    async function record(target, shifted = false) {
      await check();
      signal.throwIfAborted();
      const owner = Array.from(crypto.getRandomValues(new Uint8Array(16)),
        b => b.toString(16).padStart(2, "0")).join("");
      const phase = new Map(), held = new Set();
      let closed = false, data;
      const deadline = performance.now() + 9700;
      async function gate(d, muted, probe_ms = 0) {
        const result = await api("api/mute", {id:d.id, instance:d.instance, session:d.session,
          revision, owner, muted, probe_ms});
        if (!result?.ok) throw Error("Das Messfenster wurde nicht bestätigt.");
      }
      async function acquire(d) {
        if (d === target && !shifted) return;
        await gate(d, true);
        // A slow acknowledgement can arrive after abort or a sibling request's failure.
        // Only release our own confirmed acquisition, never another browser's gate.
        if (closed) return gate(d, false);
        held.add(d);
        phase.set(d.id, 0);
        if (d === target) {
          signal.throwIfAborted();
          await gate(d, false, PROBE);
          phase.set(d.id, PROBE);
        }
      }
      try {
        const label = target ? target.name + (shifted ? " · Kontrollmessung" : " · Normalwiedergabe") : "MacBook";
        say(label + " · Puffer läuft aus …");
        await wait(Promise.all(devices.map(acquire)), deadline);
        signal.throwIfAborted();
        let timer;
        try {
          await wait(new Promise(resolve => { timer = setTimeout(resolve, 1800); }), deadline);
        } finally { clearTimeout(timer); }
        signal.throwIfAborted();
        say(label + " · Aufnahme läuft. Bitte ruhig halten.");
        data = await wait(capture(5.4), deadline);
        await check(phase, deadline);
      } finally {
        closed = true;
        const released = await Promise.allSettled([...held].map(d => gate(d, false)));
        if (!signal.aborted && released.some(reply => reply.status === "rejected"))
          throw Error("Die Freigabe wurde nicht bestätigt. Die Messphase endet nach spätestens zehn Sekunden.");
      }
      signal.throwIfAborted();
      // Within a block the microphone checks every input frame. Between blocks
      // the sample counter must still belong to the same uninterrupted context.
      if (!Number.isSafeInteger(data.frame) || !(data.rate > 0) ||
          data.samples?.length !== Math.round(5.4 * data.rate) ||
          (rate !== undefined && (data.rate !== rate || data.frame < previousEnd)))
        throw Error("Der Mikrofontakt wurde unterbrochen. Bitte neu messen.");
      rate = data.rate;
      previousEnd = data.frame + data.samples.length;
      return dsp.stamp(analyse(data));
    }

    async function position(name, role) {
      signal.throwIfAborted();
      await wait(ready(name, role));
    }
    await check();
    await position("MacBook", "first");
    const first = await record();
    const targets = [];
    for (const d of devices) {
      await position(d.name, "target");
      const normal = await record(d);
      const shifted = await record(d, true);
      targets.push({id:d.id, normal, shifted, probe_ms:PROBE, latency_ms:d.latency_ms});
    }
    await position("MacBook", "last");
    const last = await record();
    await check();
    say("Messungen mit dem MacBook vergleichen …");
    return {solution:dsp.solve(first, targets, last), devices};
  }

  if (typeof window !== "undefined") window.WalkSession = {run};
  if (typeof module !== "undefined") module.exports = {run};
})();
