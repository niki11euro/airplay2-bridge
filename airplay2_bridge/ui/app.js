(() => {
  'use strict';
  const byId = id => document.getElementById(id);
  const editor = byId('editor');
  const form = byId('changes');
  const nameInput = byId('name');
  const latency = byId('latency');
  const player = byId('player');
  const save = byId('save');
  const flags = ['buffer_correction', 'buffer_diagnostics', 'adaptive_timing'];
  const cards = new Map();
  const number = new Intl.NumberFormat('de-DE', { maximumFractionDigits: 1 });
  const units = (n, signed = false) => Number.isFinite(n)
    ? (signed && n > 0 ? '+' : '') + number.format(n).replace('-', '−') + ' ms'
    : '–';
  let state, edit, toastTimer, timer;
  let offline = true, saving = false, generation = 0;
  let nativeRequest = '', nativeError = '';
  const nativeActive = () => state?.native?.active === true;
  const nativePreferred = () => state?.native?.preferred === true;
  const echoEnabled = () => state?.native?.echo_enabled ??
    (!state?.devices?.length || state.devices.some(d => d.id === 'echo'));
  const playerName = key => state?.devices.find(d => d.id === key)?.name ||
    (key === 'echo' ? 'Lautsprecher 1' : 'Lautsprecher 2');
  const nativeLocked = () => nativeActive() || !!nativeRequest || !!state?.native?.busy;

  async function api(path, body) {
    const write = body !== undefined;
    const url = path.startsWith('api/') ? path : 'api/' + path;
    if (!/^api\/[a-zA-Z0-9_/-]+$/.test(url)) throw new Error('Unbekannte Aktion.');
    if (write && nativeLocked() && url !== 'api/native' && url !== 'api/listen' &&
        !(url === 'api/mute' && body?.muted === false && !body.probe_ms)) {
      throw new Error('Wechsle zum Bearbeiten zu Music Assistant.');
    }
    const controller = new AbortController();
    const timed = ["api/measurement_status","api/mute","api/listen"].includes(url) ||
      (url === 'api/sendspin' && body?.action === 'tune');
    const timeout = setTimeout(() => controller.abort(), timed ? 3500 : write ? 45000 : 10000);
    try {
      const headers = { 'X-Bridge': '1', 'Accept': 'application/json' };
      if (write) headers['Content-Type'] = 'application/json';
      const response = await fetch(url, {
        method: write ? 'POST' : 'GET', headers, cache: 'no-store', mode: 'same-origin',
        redirect: url === 'api/native' ? 'error' : 'follow',
        signal: controller.signal, keepalive: (url === 'api/listen' && body?.release === true) ||
          (url === 'api/mute' && body?.muted === false && !body.probe_ms), body: write ? JSON.stringify(body) : undefined
      });
      const result = await response.json().catch(() => null);
      if (response.status === 401 || response.status === 403 || !result) {
        throw new Error('Bitte die Bridge in Home Assistant neu öffnen.');
      }
      if (!response.ok || result.ok === false) {
        throw new Error(typeof result.error === 'string' ? result.error : 'Die Bridge konnte die Anfrage nicht ausführen.');
      }
      return result;
    } catch (e) {
      if (e.name === 'AbortError' || e.name === 'TypeError') {
        throw new Error(write ? 'Die Bestätigung fehlt. Bitte prüfe den aktuellen Stand, bevor du es erneut versuchst.' :
          'Die Bridge antwortet gerade nicht. Der letzte Stand bleibt sichtbar.');
      }
      throw e;
    } finally { clearTimeout(timeout); }
  }

  function notice(msg) {
    clearTimeout(toastTimer);
    byId('toast').textContent = msg;
    byId('toast').hidden = false;
    toastTimer = setTimeout(() => { byId('toast').hidden = true; }, 5000);
  }

  function openListen(device) {
    const dlg = byId('listening'), left = byId('earlier'), right = byId('later');
    const reset = byId('listen-reset'), accept = byId('listen-save'), close = byId('listen-close');
    const error = byId('listen-error');
    if (!device || offline || saving || nativeRequest || state?.native?.busy || dlg.open) return;
    const temporary = nativeActive();
    const owner = Array.from(crypto.getRandomValues(new Uint8Array(16)),
      byte => byte.toString(16).padStart(2, '0')).join('');
    const base = device.latency_ms, revision = state.revision;
    const identity = { id: device.id, revision, instance: device.instance };
    let current = device, binding, pollTimer, pending, lastAck = 0, serial = 0;
    let desired = 0, confirmed = 0, preview = false, closed = false, stale = false, lost = false;
    const issue = msg => { error.hidden = !msg; error.textContent = msg; };
    const available = () => !stale && !lost && !closed && !saving && current.active &&
      current.measurable && !current.muted && !current.probe_ms && (!current.listening || preview || pending);
    const allowed = value => value >= -current.listen_reserve && value <= 500 &&
      base + value >= -1900 && base + value <= 2000;
    function draw() {
      if (closed) return;
      const active = current.active, end = !active && confirmed !== 0;
      const delta = end ? confirmed : desired;
      const blocked = !available();
      left.disabled = blocked || !allowed(desired - 10);
      right.disabled = blocked || !allowed(desired + 10);
      reset.disabled = blocked || (!desired && !pending);
      reset.hidden = !active;
      close.disabled = saving;
      accept.hidden = temporary || !end || stale;
      accept.disabled = accept.hidden || lost || !!pending || saving;
      accept.textContent = temporary ? '' : saving ? 'Bitte warten …' : units(base + confirmed, true) + ' übernehmen';
      byId('listen-value').textContent = units(base + delta, true);
      byId('listen-base').textContent = (temporary ? 'Direkt ' : 'Gespeichert ') +
        units(base, true) + ' · Änderung ' + units(delta, true);
      byId('listen-state').textContent = stale ? 'Abgleich beendet' : lost ? 'Verbindung unterbrochen' :
        end ? 'Zuletzt ausprobiert' : !active ? 'Warte auf AirPlay' : blocked ? 'Vorschau nicht verfügbar' :
        pending && desired !== confirmed ? 'Wird angepasst …' : preview ? 'Live · Vorschau' : 'Ausgangswert';
      byId('listen-help').textContent = stale ? 'Die Sitzung hat sich geändert. Bitte öffne den Live-Abgleich erneut.' :
        temporary && end ? 'Die Vorschau ist beendet. Die Änderung wurde nicht gespeichert.' :
        end ? 'Passt der Klang? Übernimm den Wert innerhalb von 30 Minuten. Schließen verwirft die Auswahl.' :
        !active ? 'Starte Musik am iPhone und wähle diesen Lautsprecher zusammen mit dem MacBook aus.' :
        current.muted || current.probe_ms ? 'Beende zuerst die Mikrofonmessung.' :
        blocked ? 'Warte, bis die Musik läuft und kein anderer Abgleich aktiv ist.' :
        temporary ? 'Vergleiche mit dem MacBook. Beim Schließen oder Stoppen von AirPlay endet die Vorschau.' :
        'Tippe oder nutze die Pfeiltasten. Warte nach jedem Schritt kurz, bis du ihn hörst. ' +
        'Zum Speichern AirPlay beenden und dieses Fenster offen lassen. Schließen verwirft die Vorschau.';
    }

    // Only one request in flight. A burst of clicks updates an absolute target.
    // The last click is retained even while the previous reply is on its way.
    async function send() {
      if (pending || !available()) return;
      binding ??= { ...identity, session: current.session, owner };
      const target = desired;
      serial++;
      pending = api('listen', { ...binding, delta_ms: target, release: false });
      draw();
      try {
        const reply = await pending;
        if (closed) return;
        if (reply.delta_ms !== target) throw new Error('Bestätigung für den Zeitversatz fehlt.');
        preview = true;
        lastAck = Date.now();
        confirmed = target;
        issue('');
      } catch (e) {
        if (closed) return;
        desired = confirmed;
        issue(e.message);
      } finally {
        pending = null;
        serial++;
        draw();
      }
      if (desired !== confirmed) send();
    }
    function step(delta) {
      if (!available() || !allowed(desired + delta)) return;
      desired += delta;
      draw();
      send();
    }

    async function poll() {
      const start = serial;
      try {
        if (pending || saving || document.hidden) return;
        const status = await api('measurement_status');
        if (closed || start !== serial || saving) return;
        const d = status.devices.find(item => item.id === device.id);
        if (!d || d.instance !== identity.instance || revision !== status.revision ||
            base !== d.latency_ms || (binding && binding.session !== d.session)) {
          stale = true;
          return;
        }
        if (lost) issue('');
        lost = false;
        if (current.active && !d.active) issue('');
        current = d;
        if (preview && (!d.listening || d.listen_ms !== confirmed)) {
          preview = false;
          desired = 0;
          if (d.active && d.measurable) {
            confirmed = 0;
            issue('Vorschau beendet. Mit den Pfeilen kannst du neu beginnen.');
          }
        }
        if (preview && Date.now() - lastAck >= 4000) send();
      } catch (e) {
        if (!closed && start === serial) { lost = true; issue(e.message); }
      } finally {
        draw();
        if (!closed && !stale) pollTimer = setTimeout(poll, 900);
      }
    }

    function keydown(event) {
      if (event.altKey || event.ctrlKey || event.metaKey || event.isComposing) return;
      if (event.key === 'ArrowLeft' || event.key === 'ArrowRight') {
        event.preventDefault();
        step(event.key === 'ArrowLeft' ? -10 : 10);
      }
    }
    async function finish() {
      if (closed) return;
      closed = true;
      clearTimeout(pollTimer);
      dlg.removeEventListener('keydown', keydown);
      window.removeEventListener('pagehide', hide);
      // A late preview must not arrive after the release. A lost browser
      // also loses its lease in the bridge after 20 seconds.
      if (pending) await pending.catch(() => {});
      if (binding) {
        try { await api('listen', { ...binding, delta_ms: 0, release: true }); }
        catch { notice('Rückstellung unbestätigt. Die Vorschau läuft nach spätestens 20 Sekunden aus.'); }
      }
      refresh();
    }
    function hide() { if (!saving) dlg.close(); }
    accept.onclick = async () => {
      if (temporary || nativeLocked() || accept.disabled || current.active || !binding || !confirmed) return;
      saving = true;
      draw();
      try {
        await api('update', { ...identity, session: binding.session, entity: device.entity,
          previous_ms: base, latency_ms: base + confirmed, audition: true });
        binding = null;
        dlg.close();
        notice(device.name + ' auf ' + units(base + confirmed, true) + ' eingestellt.');
      } catch (e) { issue(e.message); }
      finally { saving = false; draw(); }
    };
    left.onclick = () => step(-10);
    right.onclick = () => step(10);
    reset.onclick = () => step(-desired);
    close.onclick = hide;
    dlg.oncancel = event => { if (saving) event.preventDefault(); };
    dlg.addEventListener('close', finish, { once: true });
    dlg.addEventListener('keydown', keydown);
    window.addEventListener('pagehide', hide);
    byId('listen-name').textContent = device.name;
    issue('');
    draw();
    dlg.showModal();
    dlg.scrollTop = 0;
    poll();
  }

  function makeCard(id) {
    const card = byId('device').content.firstElementChild.cloneNode(true);
    const keys = {};
    for (const cell of card.querySelectorAll('[data-key]')) keys[cell.dataset.key] = cell;
    const editButton = card.querySelector('[data-action="edit"]');
    const meterButton = card.querySelector('[data-action="meter"]');
    const device = () => state.devices.find(d => d.id === id);
    const listenButton = card.querySelector('[data-action="listen"]');
    listenButton.addEventListener('click', () => openListen(device()));
    editButton.addEventListener('click', () => show('update', device()));
    meterButton.addEventListener('click', async () => {
      if (nativeLocked()) return;
      if (typeof window.openMeter !== 'function') {
        notice('Die Einmessung wurde nicht geladen. Bitte lade die Seite neu.');
        return;
      }
      try {
        await window.openMeter({ ...device(), revision: state.revision }, api, refresh);
      } catch (e) { notice(e.message); }
    });
    const kind = id === 'radio' || id === 'echo' ? id : 'speaker';
    card.querySelector('use').setAttribute('href', '#' + kind);
    byId('devices').append(card);
    return { card, keys, editButton, meterButton, listenButton };
  }

  function renderDevice(d) {
    if (!cards.has(d.id)) cards.set(d.id, makeCard(d.id));
    const { keys, editButton, meterButton, listenButton } = cards.get(d.id);
    const [status, color] = offline ? ['Unklar', 'warn'] :
      !d.online ? ['Offline', 'warn'] : !d.ready ? ['Startet', 'warn'] :
      d.listening ? ["Vorschau", "live"] : d.muted ? ["Stumm", "live"] : d.probe_ms ? ["Messung", "live"] : d.active ? ['Aktiv', 'live'] : ['Bereit', 'ok'];
    const values = {
      name: d.name, status, entity: d.entity, ready: d.ready ? 'Bereit' : 'Nicht bereit',
      route: [nativeActive() ? (nativePreferred() ? 'Sendspin direkt' : 'Direkt-Test') :
        d.grouped ? 'In einer Gruppe' : 'Einzeln wählbar',
        !nativeActive() && d.output_entity ? 'Sendspin → DLNA' : '',
        d.online && Number.isFinite(d.volume_pct) ? 'Lautstärke ' + d.volume_pct + ' %' : ''].filter(Boolean).join(' · '),
      clock_source: d.blockaudio ? 'BlockAudio · Shairport 5.9' : 'PCM',
      records: d.blockaudio && d.active ? (d.timed_blocks || 0) + ' / ' + (d.untimed_blocks || 0) : '–',
      damaged: d.blockaudio && d.active ? (d.block_gaps || 0) + ' / ' + (d.block_discards || 0) : '–',
      scheduling: d.blockaudio && d.active ? (d.late_blocks || 0) + ' · max. ' + units(d.max_late_ms || 0) : '–',
      stream: d.active ? d.stream_type || 'Unbekannt' : '–',
      warning: nativeActive() && d.direct_error ? d.direct_error :
        d.latency_reset ? 'Shairport hat den angeforderten Zeitversatz auf 0 ms zurückgesetzt. Die Wiedergabe kann vom eingestellten Wert abweichen.' :
        d.latency_ignored ? 'Shairport hat den angeforderten Zeitversatz ignoriert.' : '',
      requested: units(d.requested_ms, true),
      reserve: Number.isFinite(d.advance_ms) && Number.isFinite(d.listen_reserve)
        ? units(d.advance_ms + d.listen_reserve) : '–',
      max_gap: d.max_input_gap_ms ? units(d.max_input_gap_ms) : '–',
      offset: units(d.latency_ms, true), buffer: d.active ? units(d.buffered_ms) : '–',
      timing: !d.active ? '–' : !d.adaptive ? 'Fest' : d.locked ? 'Stabil' : 'Abgleich',
      error: d.active && d.adaptive ? units(d.error_ms, true) : '–',
      resyncs: d.resyncs, trims: d.trims, trimmed: units(d.trimmed_ms), input_gaps: d.input_gaps, gaps: d.gaps, drops: d.drops
    };
    for (const [k, value] of Object.entries(values)) {
      const next = String(value ?? '–');
      if (keys[k].textContent !== next) keys[k].textContent = next;
    }
    keys.warning.hidden = !values.warning;
    keys.status.dataset.state = color;
    editButton.hidden = meterButton.hidden = nativeLocked();
    editButton.disabled = meterButton.disabled = offline || nativeLocked();
    listenButton.disabled = offline || !!nativeRequest || !!state?.native?.busy || !d.ready || !Number.isInteger(d.listen_reserve);
    listenButton.setAttribute('aria-label', d.name + ' Live-Abgleich');
    editButton.setAttribute('aria-label', d.name + ' bearbeiten');
    meterButton.setAttribute('aria-label', d.name + ' einmessen');
  }

  const spinCodec = byId('sendspin-codec'), spinDelay = byId('sendspin-delay');
  const spinStart = byId('sendspin-start'), spinStop = byId('sendspin-stop');
  const spinError = byId('sendspin-error');
  const spinLive = byId('sendspin-live'), spinReset = byId('sendspin-reset');
  const spinEarlier = byId('sendspin-earlier'), spinLater = byId('sendspin-later');
  const spinRange = byId('sendspin-range'), idleRange = spinRange.textContent;
  const spinPersist = byId('sendspin-persist'), spinDisable = byId('sendspin-disable');
  const spinDirect = byId('sendspin-direct'), spinSaved = byId('sendspin-saved');
  let spinRequest, tuning, spinMode, spinStep = 10, fastUntil = 0;

  function hasTune(test) {
    return test?.active && ['mp3', 'l16'].includes(test.codec) &&
      typeof test.session === 'string' && test.session.length > 0 &&
      Number.isSafeInteger(test.seq) && test.seq >= 0 &&
      [test.base_ms, test.delay_ms, test.applied_ms, test.min_ms, test.max_ms].every(Number.isInteger) &&
      test.min_ms <= test.base_ms && test.base_ms <= test.max_ms &&
      test.min_ms <= test.delay_ms && test.delay_ms <= test.max_ms;
  }

  function canTune(test) {
    return hasTune(test) && test.adjustable && !nativeLocked() && !offline && !spinRequest && !tuning?.failed;
  }

  function hasSaved(test) {
    return ['mp3', 'l16'].includes(test.saved_codec) && Number.isInteger(test.saved_ms) &&
      test.saved_ms >= 0 && test.saved_ms <= 3000;
  }

  function resetDelay(test) {
    return test.persistent && hasSaved(test) && test.min_ms <= test.saved_ms && test.saved_ms <= test.max_ms
      ? test.saved_ms : test.base_ms;
  }

  function canPersist(test) {
    return canTune(test) && !tuning && !state.busy && typeof test.persistent === 'boolean' &&
      test.applied_ms === test.delay_ms &&
      (!test.persistent || test.delay_ms !== test.saved_ms || test.codec !== test.saved_codec);
  }

  function renderTune(test) {
    // Drop queued taps if a different test, configuration or writer took over.
    if (tuning) {
      const req = tuning.request;
      if (!hasTune(test) || !test.adjustable || offline || spinRequest ||
          test.session !== req.session || state.revision !== req.revision) {
        tuning = null;
      } else if (test.seq > req.seq && (test.seq !== req.seq + 1 || test.delay_ms !== req.delay_ms)) {
        tuning = null;
        spinError.textContent = 'Der Vorlauf wurde inzwischen geändert. Prüfe den aktuellen Wert.';
        spinError.hidden = false;
      }
    }
    spinPersist.disabled = !canPersist(test);
    spinDisable.disabled = !test?.persistent || offline || !!spinRequest || !!tuning;
    spinLive.hidden = !hasTune(test);
    if (spinLive.hidden) return;
    const value = tuning && !tuning.failed ? tuning.desired : test.delay_ms;
    const blocked = !canTune(test);
    const preview = test.persistent && value !== test.saved_ms;
    byId('sendspin-caption').textContent = preview ? 'Vorschau · Vorlauf' : 'DLNA-Vorlauf';
    byId('sendspin-target').textContent = units(value);
    byId('sendspin-origin').textContent = test.codec.toUpperCase() + ' · Start ' + units(test.base_ms);
    spinEarlier.disabled = blocked || value >= test.max_ms;
    spinLater.disabled = blocked || value <= test.min_ms;
    spinReset.disabled = blocked || value === resetDelay(test);
    spinReset.textContent = test.persistent ? 'Zurück auf ' + units(resetDelay(test)) : 'Zurücksetzen';
    spinPersist.textContent = spinRequest?.action === 'persist' ? 'Speichert …' :
      !test.persistent ? 'Dauerbetrieb aktivieren' : preview ? units(value) + ' speichern' : 'Gespeichert';
    byId('sendspin-earlier-label').textContent = units(Math.min(spinStep, test.max_ms - value) || spinStep) + ' früher';
    byId('sendspin-later-label').textContent = units(Math.min(spinStep, value - test.min_ms) || spinStep) + ' später';
    const feedback = byId('sendspin-feedback');
    const message = tuning?.failed ? 'Aktueller Wert wird abgefragt …' :
      blocked ? 'Live-Abgleich derzeit nicht verfügbar.' :
      tuning ? 'Änderung wird bestätigt …' :
      test.applied_ms !== value ? 'Im Audiostream bisher ' + units(test.applied_ms) + '.' : '';
    if (feedback.textContent !== message) feedback.textContent = message;
    feedback.hidden = !message;
  }

  async function submitTune(batch) {
    // One absolute target per request. While it is in flight additional taps
    // change only the next target, never the session or version of this write.
    const test = state.sendspin;
    const request = batch.request = {action: 'tune', revision: state.revision,
      session: test.session, seq: test.seq, delay_ms: batch.desired};
    renderTune(test);
    try {
      const {sendspin: result} = await api('sendspin', request);
      if (tuning !== batch) return;
      if (!hasTune(result) || result.session !== request.session ||
          result.seq !== request.seq + 1 || result.delay_ms !== request.delay_ms) {
        throw new Error('Bestätigung für den DLNA-Vorlauf fehlt. Bitte den Wert prüfen.');
      }
      // A poll can already have observed this write and a newer applied value.
      // Only the full status endpoint adds the current Music Assistant group.
      if (state.sendspin.seq < result.seq) state.sendspin = {paired: state.sendspin.paired, ...result};
      if (batch.desired !== result.delay_ms && canTune(state.sendspin)) {
        return submitTune(batch);
      }
    } catch (e) {
      if (tuning !== batch) return;
      batch.failed = true;
      spinError.textContent = e.message;
      spinError.hidden = false;
      renderTune(state.sendspin);
      await refresh();
    }
    if (tuning === batch) {
      tuning = null;
      renderSendspin();
      if (!batch.failed && state.sendspin.delay_ms !== state.sendspin.applied_ms) {
        fastUntil = Date.now() + 10000;
        if (timer != null) scheduleRefresh();
      }
    }
  }

  function changeTune(direction) {
    const test = state?.sendspin;
    if (!canTune(test) || byId('sendspin-panel').hidden) return;
    const value = tuning?.desired ?? test.delay_ms;
    const desired = direction ? Math.max(test.min_ms, Math.min(test.max_ms, value + direction * spinStep)) : resetDelay(test);
    if (desired === value) return;
    spinError.hidden = true;
    if (!tuning) {
      tuning = {desired};
      return submitTune(tuning);
    }
    tuning.desired = desired;
    renderTune(test);
  }

  spinEarlier.addEventListener('click', () => changeTune(1));
  spinLater.addEventListener('click', () => changeTune(-1));
  spinReset.addEventListener('click', () => changeTune(0));
  const spinSteps = [1, 5, 10];
  for (const step of spinSteps) {
    byId('sendspin-step-' + step).addEventListener('click', () => {
      spinStep = step;
      for (const n of spinSteps) byId('sendspin-step-' + n).setAttribute('aria-pressed', String(n === step));
      renderTune(state?.sendspin);
    });
  }
  document.addEventListener('keydown', event => {
    if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return;
    if (event.defaultPrevented || event.isComposing || event.altKey || event.ctrlKey ||
        event.metaKey || event.shiftKey || document.hidden || byId('sendspin-panel').hidden ||
        !canTune(state?.sendspin) || document.querySelector('dialog[open]')) return;
    if (event.target !== document.body && event.target !== byId('sendspin-toggle') &&
        !event.target.closest('#sendspin-live button')) return;
    event.preventDefault();
    changeTune(event.key === 'ArrowLeft' ? 1 : -1);
  });

  function renderSendspin() {
    const test = nativeLocked() ? null : state?.sendspin;
    renderTune(test);
    byId('sendspin').hidden = !test;
    if (!test) return;

    const active = !!test.active, permanent = !!test.persistent;
    const idle = !active && !permanent;
    const badge = byId('sendspin-badge');
    badge.textContent = offline ? 'Unklar' : permanent ? 'Dauerbetrieb' : active ? 'Test' : 'Aus';
    badge.dataset.state = offline ? 'warn' : permanent ? 'ok' : active ? 'live' : '';
    const stage = byId('sendspin-stage');
    const message = offline ? 'Verbindung unterbrochen. Der Teststatus ist unklar.' : test.stage || '';
    if (stage.textContent !== message) stage.textContent = message;
    stage.hidden = !message;

    // Prefill once when entering idle. Do not overwrite edits on every poll.
    const mode = idle ? 'idle' : (permanent ? 'saved:' : 'test:') + test.session;
    if (spinMode !== mode) {
      spinMode = mode;
      spinDirect.checked = true;
      if (idle && hasSaved(test)) {
        spinCodec.value = test.saved_codec;
        spinDelay.value = test.saved_ms;
      }
    }
    if (active) {
      spinCodec.value = test.codec;
      spinDelay.value = test.base_ms ?? test.delay_ms;
    }
    spinSaved.hidden = !hasSaved(test);
    spinSaved.textContent = spinSaved.hidden ? '' : (permanent ? 'Gespeichert' : 'Zuletzt gespeichert') +
      ' · ' + test.saved_codec.toUpperCase() + ' · ' + units(test.saved_ms);
    byId('sendspin-before').hidden = !idle;
    byId('sendspin-options').hidden = permanent || (active && !spinLive.hidden);
    byId('sendspin-save').hidden = spinLive.hidden || typeof test.persistent !== 'boolean';
    byId('sendspin-direct-row').hidden = permanent;
    byId('sendspin-group-note').hidden = permanent || !spinDirect.checked;
    spinDirect.disabled = permanent || !!spinRequest;
    byId('sendspin-end').hidden = !permanent;
    spinDisable.textContent = spinRequest?.action === 'disable' ? 'Wird beendet …' : 'Dauerbetrieb beenden';
    const paired = echoEnabled() && !!test.paired;
    byId('sendspin-paired').hidden = !paired;
    byId('sendspin-echo').hidden = byId('sendspin-group').hidden = !echoEnabled();
    byId('sendspin-airplay').hidden = paired || !(permanent && test.direct);
    byId('sendspin-ma').hidden = paired || (permanent && test.direct);
    byId('sendspin-expiry').hidden = byId('sendspin-time').hidden = permanent;
    byId('sendspin-help').hidden = permanent && spinLive.hidden;
    spinRange.textContent = spinLive.hidden ? idleRange :
      'Live kannst du den Startwert um bis zu ±300 ms ändern. Möglich sind ' +
      units(test.min_ms) + ' bis ' + units(test.max_ms) + '.';
    spinCodec.disabled = spinDelay.disabled = !idle || !!spinRequest;
    spinStart.hidden = !idle;
    spinStart.disabled = !idle || offline || state.busy || !!spinRequest;
    spinStart.textContent = spinRequest?.action === 'start' ? 'Startet …' : 'Test starten';
    spinStop.hidden = !active || permanent;
    spinStop.disabled = spinStop.hidden || (!!spinRequest && spinRequest.action !== 'start');
    spinStop.textContent = spinRequest?.action === 'stop' ? 'Stoppt …' : 'Test stoppen';

    byId('sendspin-stats').hidden = !active || offline;
    byId('sendspin-lead-help').hidden = !active || offline || !Number.isFinite(test.stats?.send_ahead_ms);
    if (!active || offline) return;
    byId('sendspin-clock').textContent = test.synced ? 'Synchronisiert' : 'Warte auf Abgleich';
    for (const [name, value] of [['buffer', test.live_buffer_ms], ['lead', test.stats?.send_ahead_ms]]) {
      byId('sendspin-' + name + '-row').hidden = !Number.isFinite(value);
      byId('sendspin-' + name).textContent = units(value);
    }
    const seconds = test.remaining;
    byId('sendspin-remaining').textContent = Number.isInteger(seconds) && seconds >= 0
      ? Math.floor(seconds / 60) + ' min ' + (seconds % 60) + ' s' : '–';
    for (const key of ['started', 'received', 'sent', 'recovered', 'late', 'overflow', 'pos_changes']) {
      const count = test.stats?.[key];
      byId('sendspin-' + key).textContent = Number.isFinite(count) ? number.format(count) : '–';
    }
  }

  async function sendspin(action) {
    if (nativeLocked()) return;
    const request = { action };
    const test = state?.sendspin;
    if (action === 'start') {
      if (spinStart.disabled || !spinDelay.reportValidity()) return;
      Object.assign(request, { revision: state.revision, codec: spinCodec.value, delay_ms: spinDelay.valueAsNumber });
    } else if (action === 'persist' || action === 'disable') {
      if (!test || byId('sendspin-panel').hidden || (action === 'persist' ? !canPersist(test) : spinDisable.disabled)) return;
      Object.assign(request, { revision: state.revision, session: test.session, seq: test.seq });
      if (action === 'persist') {
        request.delay_ms = test.applied_ms;
        request.direct = test.persistent ? test.direct : spinDirect.checked;
      }
    } else if (spinStop.disabled || !test?.active || test.persistent) return;
    spinRequest = request;
    spinError.hidden = true;
    renderSendspin();
    try {
      await api('sendspin', request);
    } catch (e) {
      if (spinRequest === request) {
        spinError.textContent = e.message;
        spinError.hidden = false;
      }
    } finally {
      // Stop can supersede a slow start once the status reports an active test.
      if (spinRequest === request) await refresh();
      if (spinRequest === request) {
        spinRequest = null;
        renderSendspin();
      }
    }
  }

  byId('sendspin-toggle').addEventListener('click', event => {
    const panel = byId('sendspin-panel');
    panel.hidden = !panel.hidden;
    event.currentTarget.setAttribute('aria-expanded', String(!panel.hidden));
  });
  spinStart.addEventListener('click', () => sendspin('start'));
  spinStop.addEventListener('click', () => sendspin('stop'));
  spinDirect.addEventListener('change', renderSendspin);
  spinPersist.addEventListener('click', () => sendspin('persist'));
  spinDisable.addEventListener('click', () => sendspin('disable'));

  const nativeToken = byId('native-token');
  const securePairing = () => globalThis.isSecureContext && globalThis.location?.protocol === 'https:';
  const playing = () => state.devices.some(d => d.active);
  function canSwitch(action) {
    const n = state?.native;
    if (!n || offline || saving || nativeRequest || n.busy || state.busy || spinRequest || tuning) return false;
    // Saving the current route never restarts either player. A route change needs idle inputs.
    if (action === 'prefer') return nativeActive() && n.preferred === false;
    if (playing()) return false;
    if (action === 'pair') {
      const length = nativeToken.value.trim().length;
      return echoEnabled() && !!n.needs_pairing && securePairing() && length > 0 && length <= 512;
    }
    if (action === 'stop') return nativeActive() || nativePreferred();
    return action === 'start' && !nativeActive() && n.available === true;
  }

  function renderNative() {
    const n = state?.native, active = nativeActive(), preferred = nativePreferred();
    const section = byId('native');
    section.hidden = !n;
    const needsPairing = echoEnabled() && !!n?.needs_pairing;
    const pairing = needsPairing && !!securePairing();
    if (!pairing || offline || nativeRequest) nativeToken.value = '';
    if (!n) return;
    const echo = echoEnabled() ? playerName('echo') : '', radio = playerName('radio');
    section.dataset.active = String(active);
    byId('native-title').textContent = !preferred ? 'Direkt-Test' : active ? 'Sendspin direkt' : 'Music Assistant';
    const badge = byId('native-badge');
    const seconds = Math.max(0, n.remaining_s || 0);
    badge.hidden = !preferred && !active && n.available && !n.busy && !offline;
    badge.dataset.state = offline || n.busy || !active ? 'warn' : preferred ? 'ok' : 'live';
    badge.textContent = offline ? 'Unklar' : n.busy ? 'Bitte warten' :
      preferred ? (active ? 'Dauerbetrieb' : 'Rückweg aktiv') :
      !active ? needsPairing ? 'Kopplung nötig' : 'Nicht verfügbar' :
      seconds ? 'Noch ' + Math.ceil(seconds / 60) + ' min' : 'Endet im Leerlauf';
    const start = byId('native-start'), stop = byId('native-stop'), prefer = byId('native-prefer');
    start.hidden = active;
    prefer.hidden = !active || n.preferred !== false;
    stop.hidden = !active && !preferred;
    start.disabled = !canSwitch('start');
    prefer.disabled = !canSwitch('prefer');
    stop.disabled = !canSwitch('stop');
    start.textContent = nativeRequest === 'start' ? 'Startet …' : preferred ? 'Jetzt direkt starten' : 'Direkt-Test starten';
    prefer.textContent = nativeRequest === 'prefer' ? 'Speichert …' : 'Als Standard festlegen';
    stop.textContent = nativeRequest === 'stop' ? 'Wird beendet …' : !preferred ? 'Test beenden' :
      active ? 'Zu Music Assistant wechseln' : 'Automatischen Start deaktivieren';
    const help = byId('native-help');
    if (!echo && preferred) {
      help.textContent = active
        ? 'Wähle „' + radio + '“ in AirPlay aus. Die Bridge sendet den Ton über DLNA an das Radio. Der Live-Abgleich gilt nur als Vorschau.'
        : 'Sobald das Radio frei ist, startet die Bridge automatisch wieder mit Sendspin direkt.';
    } else if (preferred) {
      help.textContent = active
        ? 'Beide Lautsprecher haben in AirPlay getrennte Lautstärken. Der Live-Abgleich gilt nur als Vorschau.'
        : 'Sobald beide Lautsprecher frei sind, startet die Bridge automatisch wieder mit Sendspin direkt.';
    } else if (active) {
      help.textContent = (echo ? 'Wähle beide Lautsprecher einzeln am iPhone aus. Vergleiche beide mit dem MacBook.' :
        'Wähle „' + radio + '“ in AirPlay aus und vergleiche es mit dem MacBook.') +
        ' Der Live-Abgleich ist vorübergehend.' +
        (prefer.hidden ? '' : ' Du kannst den Direktbetrieb ohne Unterbrechung als Standard für künftige Starts festlegen.');
    } else {
      help.textContent = (echo ? 'Beide Lautsprecher' : 'Das Radio') + ' ohne Music Assistant testen. Nach 60 Minuten wechselt die Bridge im nächsten Leerlauf zurück. Ein Neustart beendet den Test sofort.';
    }
    const profile = byId('native-profile');
    profile.hidden = !preferred && !active;
    const offsets = n.ma_offsets;
    const values = (echo && Number.isInteger(offsets?.echo) ? ' · ' + echo + ' ' + units(offsets.echo, true) : '') +
      (Number.isInteger(offsets?.radio) ? ' · ' + radio + ' ' + units(offsets.radio, true) : '');
    profile.textContent = (active && preferred ? 'Ein Wechsel deaktiviert den automatischen Direktstart. ' : '') +
      (active ? 'Bei Music Assistant gilt wieder das gespeicherte Profil' : 'Gespeichertes Music-Assistant-Profil') + values;
    const status = byId('native-status');
    const message = [
      active && echo && n.echo && echo + ' · ' + n.echo,
      active && n.radio && radio + ' · ' + n.radio,
      playing() && (preferred ? 'Zum Wechseln AirPlay stoppen.' :
        active ? 'Zum Beenden AirPlay stoppen.' : 'Zum Starten AirPlay stoppen.')
    ].filter(Boolean).join(' / ');
    if (message !== status.textContent) status.textContent = message;
    status.hidden = !message;
    byId('native-pairing').hidden = !pairing;
    nativeToken.disabled = !pairing || offline || !!nativeRequest || n.busy || state.busy || playing();
    const info = byId('native-pair-info');
    info.hidden = !needsPairing;
    info.textContent = !needsPairing ? '' : !pairing ? 'Öffne Home Assistant über HTTPS, um den Echo mit der Bridge zu koppeln.' :
      nativeToken.value.trim().length > 512 ? 'Das Token ist zu lang.' : 'Das Panel speichert das Token nicht.';
    byId('native-pair').hidden = !pairing;
    byId('native-pair').disabled = !canSwitch('pair');
    byId('native-pair').textContent = nativeRequest === 'pair' ? 'Koppelt …' : 'Echo koppeln';
    const error = byId('native-error');
    const problem = nativeError || n.error || '';
    if (error.textContent !== problem) error.textContent = problem;
    error.hidden = !problem;
  }

  async function switchNative(action) {
    if (!canSwitch(action)) return;
    const request = {action, revision: state.revision};
    if (action === 'pair') request.token = nativeToken.value.trim();
    nativeToken.value = '';
    nativeRequest = action;
    nativeError = '';
    render();
    try {
      await api('native', request);
    } catch (e) {
      nativeError = action === 'pair' ? 'Kopplung nicht bestätigt. Bitte prüfe den Status und das Token.' : e.message;
    } finally {
      await refresh();
      nativeRequest = '';
      render();
    }
  }

  for (const action of ['start', 'stop', 'prefer', 'pair']) {
    byId('native-' + action).addEventListener('click', () => switchNative(action));
  }
  nativeToken.addEventListener('input', renderNative);
  globalThis.addEventListener?.('pagehide', () => { nativeToken.value = ''; });

  function render() {
    byId('walk-bar').hidden = byId('new').hidden = byId('settings').hidden = nativeLocked();
    byId('walk-open').disabled = byId('new').disabled = byId('settings').disabled = offline || nativeLocked();
    byId('offline').hidden = !offline;
    const devices = state?.devices ?? [];
    const total = devices.length;
    const active = devices.filter(d => d.active).length;
    byId('overview').textContent = offline ? 'Verbindung unterbrochen' :
      total + (total === 1 ? ' Gerät' : ' Geräte') + ' · ' + active + ' aktiv';
    byId('empty').hidden = offline || nativeLocked() || total !== 0;
    for (const [id, record] of cards) {
      if (!devices.some(d => d.id === id)) { record.card.remove(); cards.delete(id); }
    }
    devices.forEach(renderDevice);
    for (const label of document.querySelectorAll?.('[data-player]') || []) {
      label.textContent = playerName(label.dataset.player);
    }
    renderNative();
    renderSendspin();
    if (state) {
      const onOff = value => value ? 'an' : 'aus';
      byId('summary').textContent = nativeActive() ?
        (nativePreferred() ? 'Sendspin direkt · Standard auch nach einem Neustart' : 'Direkt-Test · Die gespeicherten Werte bleiben erhalten.') :
        'Zeitkorrektur ' + onOff(state.settings.adaptive_timing) +
        ' · Pufferkorrektur ' + onOff(state.settings.buffer_correction);
      byId('version').textContent = state.version ? 'Version ' + state.version : '';
    }
    guard();
  }

  function scheduleRefresh() {
    clearTimeout(timer);
    if (document.hidden) return;
    const test = state?.sendspin;
    const applying = !offline && test?.adjustable && test.applied_ms !== test.delay_ms &&
      Date.now() < fastUntil && !byId('sendspin-panel').hidden;
    timer = setTimeout(refresh, applying ? 500 : 4000);
  }

  async function refresh() {
    clearTimeout(timer);
    timer = null;
    const token = ++generation;
    try {
      const next = await api('status');
      if (token !== generation) return;
      if (!Array.isArray(next.devices) || !Array.isArray(next.players) || !next.settings) {
        throw new Error('Die Bridge hat einen unvollständigen Status gemeldet.');
      }
      // A status read started before an acknowledged tune may finish after it.
      const current = state?.sendspin;
      if (hasTune(current) && next.sendspin?.active && current.session === next.sendspin.session &&
          next.sendspin.seq < current.seq) next.sendspin = current;
      if (state && (nativeActive() !== !!next.native?.active || nativePreferred() !== !!next.native?.preferred || state.revision !== next.revision ||
          state.native?.needs_pairing !== next.native?.needs_pairing || echoEnabled() !== (next.native?.echo_enabled !== false))) {
        nativeToken.value = '';
        nativeError = '';
        if (nativeActive() !== !!next.native?.active) document.querySelector('dialog[open]')?.close();
      }
      state = next;
      offline = false;
    } catch (e) {
      if (token !== generation) return;
      offline = true;
      byId('connection-error').textContent = e.message;
    } finally {
      if (token === generation) {
        render();
        scheduleRefresh();
      }
    }
    return state;
  }

  function guard() {
    if (!editor.open || !edit) return;
    let reason = '';
    const current = state.devices.find(d => d.id === edit.id);
    const empty = edit.action === 'add' && !state.players.length;
    byId('no-player').hidden = !empty || state.catalog_ready === false;
    byId('name-row').hidden = byId('latency-row').hidden = empty;
    if (edit.action === 'add' && !saving && edit.list !== JSON.stringify(state.players)) {
      const selected = player.value;
      edit.list = JSON.stringify(state.players);
      player.replaceChildren(new Option(empty ? 'Keine freien Geräte' : 'Gerät auswählen', ''));
      for (const p of state.players) player.add(new Option(p.name + ' · ' + p.entity, p.entity));
      player.value = state.players.some(p => p.entity === selected) ? selected : '';
    }
    if (offline) reason = 'Warte auf die Verbindung zur Bridge.';
    else if (nativeLocked()) reason = 'Wechsle zum Bearbeiten zu Music Assistant.';
    else if (state.busy && !saving) reason = 'Die Bridge übernimmt gerade eine Änderung.';
    else if (edit.action === 'add' && state.catalog_ready === false) {
      reason = 'Music Assistant ist gerade nicht erreichbar. Die Bridge versucht es automatisch erneut.';
    }
    else if (edit.revision !== state.revision) {
      reason = 'Die Einstellungen haben sich geändert. Bitte schließe den Dialog und öffne ihn erneut.';
    } else if (edit.action === 'settings') {
      if (state.devices.some(d => d.active)) reason = 'Beende zuerst die AirPlay-Wiedergabe auf allen Geräten.';
    } else if (edit.action !== 'add' && !current) reason = 'Dieses Gerät wurde inzwischen entfernt.';
    else if (current?.active) reason = 'Beende zuerst die AirPlay-Wiedergabe auf diesem Gerät.';
    byId('blocked').textContent = reason;
    byId('blocked').hidden = !reason;
    save.disabled = saving || !!reason || (edit.action === 'add' && !player.value);
    byId('remove').disabled = saving || !!reason;
    byId('remove').hidden = edit.action !== 'update' || edit.managed;
    form.querySelectorAll('[data-dismiss], [data-step]').forEach(b => { b.disabled = saving; });
    player.disabled = saving || empty || edit.action !== 'add';
    const useFields = edit.action === 'add' || edit.action === 'update';
    nameInput.disabled = latency.disabled = saving || empty || !useFields;
    flags.forEach(id => { byId(id).disabled = saving || edit.action !== 'settings'; });
  }

  function suggestName() {
    const item = state.players.find(p => p.entity === player.value);
    if (!item) return;
    let name = (item.name || '').normalize('NFC').replace(/[^\p{L}\p{N}_ -]/gu, ' ').replace(/ +/g, ' ').trim().slice(0, 35);
    while (new TextEncoder().encode(name).length > 46) name = name.slice(0, -1);
    nameInput.value = name.trim();
    nameInput.setCustomValidity('');
  }

  function latencyHint() {
    byId('latency-caution').hidden = !(latency.valueAsNumber < -900);
  }

  function show(action, d = {}) {
    if (offline || saving || nativeLocked()) return;
    form.reset();
    edit = { action, revision: state.revision, id: d.id, managed: d.managed };
    const adding = action === 'add';
    const deleting = action === 'delete';
    byId('modal-title').textContent = {
      add: 'Gerät hinzufügen', update: 'Gerät bearbeiten', settings: 'Einstellungen', delete: 'Gerät entfernen?'
    }[action];
    byId('preferences').hidden = action !== 'settings';
    byId('fields').hidden = !adding && action !== 'update';
    byId('player-row').hidden = !adding;
    byId('existing-player').hidden = adding;
    byId('existing-player').textContent = d.entity || '';
    byId('apple-note').hidden = !adding;
    byId('confirm-text').hidden = !deleting;
    byId('confirm-text').textContent = deleting
      ? '„' + d.name + '“ verschwindet aus der AirPlay-Auswahl. Das Gerät bleibt in Music Assistant erhalten.' : '';
    byId('request-error').hidden = true;
    if (adding) player.replaceChildren();
    flags.forEach(key => { byId(key).checked = state.settings[key]; });
    nameInput.value = d.name || '';
    nameInput.setCustomValidity('');
    latency.value = d.latency_ms ?? 0;
    latencyHint();
    save.classList.toggle('danger', deleting);
    save.textContent = deleting ? 'Entfernen' : adding ? 'Hinzufügen' : 'Speichern';
    if (!editor.open) editor.showModal();
    editor.scrollTop = 0;
    guard();
    if (deleting) form.querySelector('.actions [data-dismiss]').focus();
  }

  function requestBody() {
    const body = { revision: edit.revision };
    if (edit.action === 'settings') {
      for (const key of flags) body[key] = byId(key).checked;
    } else if (edit.action === 'delete') body.id = edit.id;
    else {
      const name = nameInput.value.normalize('NFC').trim();
      let error = '';
      if (!/^[\p{L}\p{N}_ -]{1,35}$/u.test(name)) error = 'Erlaubt sind Buchstaben, Ziffern, Leerzeichen, Bindestrich und Unterstrich.';
      else if (new TextEncoder().encode(name).length > 46) error = 'Bitte kürze den Namen etwas.';
      else if (state.devices.some(d => d.id !== edit.id && d.name.toLocaleLowerCase('de') === name.toLocaleLowerCase('de'))) {
        error = 'Diesen Namen verwendet bereits ein anderer Lautsprecher.';
      }
      nameInput.setCustomValidity(error);
      if (!form.reportValidity()) return;
      if (edit.action === 'add') body.entity = player.value;
      else body.id = edit.id;
      body.name = name;
      body.latency_ms = latency.valueAsNumber;
    }
    return body;
  }

  form.addEventListener('submit', async event => {
    event.preventDefault();
    guard();
    if (save.disabled) return;
    const body = requestBody();
    if (!body) return;
    const { action } = edit;
    const label = save.textContent;
    saving = true;
    byId('request-error').hidden = true;
    save.textContent = 'Bitte warten …';
    guard();
    try {
      await api(action, body);
      editor.close();
      notice({ add: 'Gerät hinzugefügt.', update: 'Gerät gespeichert.', delete: 'Gerät aus der Bridge entfernt.',
        settings: 'Einstellungen gespeichert.' }[action]);
    } catch (e) {
      byId('request-error').textContent = e.message;
      byId('request-error').hidden = false;
    } finally {
      save.textContent = label;
      saving = false;
      await refresh();
    }
  });
  form.addEventListener('input', () => {
    latencyHint();
    nameInput.setCustomValidity('');
    byId('request-error').hidden = true;
  });
  player.addEventListener('change', () => { suggestName(); guard(); });
  for (const button of form.querySelectorAll('[data-step]')) {
    button.addEventListener('click', () => {
      const value = Number.isFinite(latency.valueAsNumber) ? latency.valueAsNumber : 0;
      latency.value = Math.max(-1900, Math.min(2000, Math.round(value) + Number(button.dataset.step)));
      latencyHint();
      byId('request-error').hidden = true;
    });
  }
  editor.addEventListener('cancel', event => { if (saving) event.preventDefault(); });
  form.querySelectorAll('[data-dismiss]').forEach(b => b.addEventListener('click', () => editor.close()));
  byId('remove').addEventListener('click', () => {
    guard();
    if (!byId('remove').disabled && !edit.managed) show('delete', state.devices.find(d => d.id === edit.id));
  });
  byId('new').addEventListener('click', () => show('add'));
  byId('walk-open').addEventListener('click', () => {
    if (offline || !state || saving || nativeLocked()) return;
    if (!window.openWalk || !window.WalkSession || !window.WalkDSP)
      return notice('Bitte die Bridge neu laden. Der Rundgang ist noch nicht verfügbar.');
    window.openWalk(api, refresh, state.devices);
  });
  byId('settings').addEventListener('click', () => show('settings'));
  byId('retry').addEventListener('click', refresh);
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) {
      nativeToken.value = '';
      byId('native-pair').disabled = true;
      clearTimeout(timer);
    }
    else refresh();
  });
  refresh();
})();
