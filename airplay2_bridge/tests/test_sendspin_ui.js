/* Exercise app.js without a real player, network, browser profile or timers. */
'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {join} = require('node:path');
const vm = require('node:vm');

const ui = name => readFileSync(join(__dirname, '../ui', name), 'utf8');
const html = ui('index.html');

async function setup(sendspin, transport = {}) {
  const status = {revision: 7, devices: [], players: [], settings: {}, sendspin};
  const posts = [];
  const nodes = {};
  for (const [tag, id] of html.matchAll(/<[^<>]+\bid="([^"]+)"[^>]*>/g)) {
    nodes[id] = {
      hidden: /\bhidden\b/.test(tag), disabled: /\bdisabled\b/.test(tag), dataset: {},
      value: tag.match(/value="([^"]+)"/)?.[1],
      addEventListener(name, fn) { this[name] = () => fn({currentTarget: this}); },
      setAttribute(key, value) { this[key] = value; },
      querySelectorAll() { return []; }
    };
  }
  const spin = key => nodes['sendspin-' + key];
  spin('codec').value = html.match(/id="sendspin-codec">\s*<option value="([^"]+)"/)[1];
  const delay = spin('delay');
  Object.defineProperty(delay, 'valueAsNumber', {get: () => Number(delay.value)});
  delay.reportValidity = () => delay.value !== '' && Number.isInteger(delay.valueAsNumber)
    && delay.value >= 0 && delay.value <= 3000;
  const document = {body: {}, getElementById: id => nodes[id], querySelector() { return null; },
    addEventListener(name, fn) { this[name] = fn; }};
  async function fetch(url, options) {
    if (url === 'api/status') return {ok: true, json: async () => transport.poll?.() ?? structuredClone(status)};
    posts.push({url, method: options.method, body: JSON.parse(options.body)});
    return {ok: true, json: async () => transport.reply?.(posts.at(-1).body, status) ?? {ok: true}};
  }
  vm.runInNewContext(ui('app.js'), {document, fetch, AbortController, setTimeout() {}, clearTimeout() {}});
  await new Promise(resolve => setImmediate(resolve));
  return {status, posts, spin, document, card: nodes.sendspin, refresh: nodes.retry.click};
}

test('Sendspin stays opt-in, absent on older bridges and collapsed on first use', async () => {
  const {status, posts, spin, card, refresh} = await setup();
  assert.equal(card.hidden, true);
  status.sendspin = {active: false};
  await refresh();
  assert.equal(card.hidden, false);
  assert.equal(spin('panel').hidden, true);
  spin('toggle').click();
  assert.equal(spin('panel').hidden, false);
  assert.deepEqual(posts, []);
  await spin('start').click();
  assert.deepEqual(posts, [{url: 'api/sendspin', method: 'POST',
    body: {action: 'start', revision: 7, codec: 'l16', delay_ms: 400}}]);
});

test('Idle polling preserves unsent choices, validates the lead and uses the latest revision', async () => {
  const {status, posts, spin, refresh} = await setup({active: false, delay_ms: 400, codec: 'l16'});
  for (const value of ['', -1, 0.1, 3001]) {
    spin('delay').value = value;
    await spin('start').click();
  }
  assert.deepEqual(posts, []);
  spin('delay').value = '0';
  spin('codec').value = 'mp3';
  status.revision++;
  await refresh();
  await spin('start').click();
  assert.deepEqual(posts[0].body, {action: 'start', revision: 8, codec: 'mp3', delay_ms: 0});
});

test('Active guest playback can be stopped with the panel closed even while the bridge is busy', async () => {
  const {status, posts, spin, refresh} = await setup({active: true, stage: 'A < B', synced: true,
    codec: 'mp3', delay_ms: 3000, remaining: 125, stats: {received: 50, pos_changes: 0}});
  status.busy = true;
  await refresh();
  assert.equal(spin('stage').textContent, 'A < B');
  assert.equal(spin('remaining').textContent, '2 min 5 s');
  assert.equal(spin('pos_changes').textContent, '0');
  assert.equal(spin('delay').value, 3000);
  assert.ok(spin('delay').disabled && spin('codec').disabled);
  assert.ok(spin('panel').hidden && !spin('stop').hidden && !spin('stop').disabled);
  await spin('stop').click();
  assert.deepEqual(posts, [{url: 'api/sendspin', method: 'POST', body: {action: 'stop'}}]);
  status.sendspin = {active: false, stage: 'Beendet'};
  status.busy = false;
  await refresh();
  assert.ok(spin('stop').hidden && !spin('start').disabled && !spin('delay').disabled);
});

function active(overrides = {}) {
  return {active: true, codec: 'l16', session: 'session-one', seq: 0, adjustable: true,
    min_ms: 100, max_ms: 700, base_ms: 400, delay_ms: 400, applied_ms: 400, ...overrides};
}

function accepted(request, status) {
  const s = status.sendspin;
  assert.equal(request.session, s.session);
  assert.equal(request.seq, s.seq);
  s.seq++;
  s.delay_ms = request.delay_ms;
  return {ok: true, sendspin: structuredClone(s)};
}

for (const codec of ['mp3', 'l16']) {
  test(codec + ': idle tuning uses absolute, versioned targets and the original start value', async () => {
    const {spin, posts, status, refresh} = await setup(active({codec}), {reply: accepted});
    spin('toggle').click();
    assert.ok(!spin('live').hidden && spin('reset').disabled);
    await spin('earlier').click();
    assert.deepEqual(posts[0].body,
      {action: 'tune', revision: 7, session: 'session-one', seq: 0, delay_ms: 410});
    assert.equal(spin('target').textContent, '410 ms');
    assert.match(spin('feedback').textContent, /400 ms/);
    spin('step-5').click();
    await spin('later').click();
    spin('step-1').click();
    await spin('earlier').click();
    await spin('reset').click();
    assert.deepEqual(posts.map(p => [p.body.seq, p.body.delay_ms]), [[0, 410], [1, 405], [2, 406], [3, 400]]);
    status.sendspin.adjustable = false;
    await refresh();
    await spin('later').click();
    assert.ok(spin('earlier').disabled && spin('later').disabled && spin('reset').disabled);
    assert.equal(posts.length, 4);
  });
}

test('Burst taps coalesce behind a single write even when a poll arrives first', async () => {
  let release;
  const gate = new Promise(resolve => { release = resolve; });
  const transport = {reply: async (req, state) => {
    const result = accepted(req, state);
    await gate;
    return result;
  }};
  const {spin, posts, refresh} = await setup(active(), transport);
  spin('toggle').click();
  const pending = spin('earlier').click();
  for (let i = 0; i < 8; i++) spin('earlier').click();
  spin('later').click();
  await refresh();
  assert.equal(posts.length, 1);
  assert.equal(spin('target').textContent, '480 ms');
  release();
  await pending;
  assert.deepEqual(posts.map(p => [p.body.seq, p.body.delay_ms]), [[0, 410], [1, 480]]);
  assert.equal(spin('target').textContent, '480 ms');
});

test('Late poll cannot roll back an acknowledged adjustment. The next step uses the new version', async () => {
  const transport = {reply: accepted};
  const {spin, posts, refresh, status} = await setup(active({delay_ms: 697}), transport);
  spin('toggle').click();
  let release;
  const before = structuredClone(status);
  transport.poll = () => new Promise(resolve => { release = () => resolve(before); });
  const old = refresh();
  await spin('earlier').click();
  release();
  await old;
  assert.equal(spin('target').textContent, '700 ms');
  assert.ok(spin('earlier').disabled);
  await spin('later').click();
  assert.deepEqual(posts.map(p => [p.body.seq, p.body.delay_ms]), [[0, 700], [1, 690]]);
});

for (const replacement of [{active: false}, active({session: 'new'}), active({seq: 2, delay_ms: 399})]) {
  test('Discard a delayed reply and queued taps when status changes to ' + (replacement.session || 'stopped'), async () => {
    let release;
    const gate = new Promise(resolve => { release = resolve; });
    const {spin, posts, refresh, status} = await setup(active(), {reply: () => gate});
    spin('toggle').click();
    const pending = spin('earlier').click();
    spin('earlier').click();
    status.sendspin = replacement;
    await refresh();
    release({ok: true, sendspin: active({delay_ms: 410, seq: 1})});
    await pending;
    assert.equal(posts.length, 1);
    if (replacement.active) assert.equal(spin('target').textContent, replacement.delay_ms + ' ms');
    else assert.ok(spin('live').hidden);
  });
}

test('Rejected changes drop queued taps and reload the authoritative value without retrying', async () => {
  const {spin, posts} = await setup(active(), {reply: () => ({ok: false, error: 'Veraltet'})});
  spin('toggle').click();
  const pending = spin('later').click();
  spin('later').click();
  await pending;
  assert.equal(posts.length, 1);
  assert.equal(spin('target').textContent, '400 ms');
  assert.ok(!spin('error').hidden && !spin('earlier').disabled);
  assert.equal(spin('error').textContent, 'Veraltet');
});

test('Keyboard shortcuts respect the collapsed panel, dialogs, unrelated inputs and modifier keys', async () => {
  const {spin, document, posts} = await setup(active({delay_ms: 101}), {reply: accepted});
  const key = {key: 'ArrowRight', target: document.body, preventDefault() { this.handled = true; }};
  document.keydown(key);
  spin('toggle').click();
  document.keydown({...key, target: {closest() { return null; }}});
  document.keydown({...key, altKey: true});
  document.querySelector = () => ({open: true});
  document.keydown(key);
  assert.equal(posts.length, 0);
  document.querySelector = () => null;
  document.keydown(key);
  assert.ok(key.handled && spin('later').disabled);
  assert.equal(posts[0].body.delay_ms, 100);
});

function profile(overrides = {}) {
  return active({persistent: true, direct: true, codec: 'mp3', delay_ms: 420, applied_ms: 420,
    saved_ms: 420, saved_codec: 'mp3', remaining: null, ...overrides});
}

for (const direct of [true, false]) {
  test('Persist only confirmed audio, preserving the initial AirPlay choice ' + direct, async () => {
    const transport = {reply(req, status) {
      if (req.action === 'tune') return accepted(req, status);
      const s = status.sendspin;
      Object.assign(s, {persistent: true, direct: req.direct, saved_ms: req.delay_ms,
        saved_codec: s.codec, seq: s.seq + 1, remaining: null});
      return {ok: true};
    }};
    const {spin, posts, status, refresh} = await setup(profile({persistent: false, direct: false,
      saved_ms: null, saved_codec: null, remaining: 600}), transport);
    spin('toggle').click();
    assert.ok(spin('direct').checked && !spin('direct-row').hidden && !spin('persist').disabled);
    spin('direct').checked = direct;
    spin('direct').change();
    assert.equal(spin('group-note').hidden, !direct);
    await refresh();
    await spin('persist').click();
    assert.deepEqual(posts[0].body,
      {action: 'persist', revision: 7, session: 'session-one', seq: 0, delay_ms: 420, direct});
    assert.equal(spin('badge').textContent, 'Dauerbetrieb');
    assert.equal(spin('saved').textContent, 'Gespeichert · MP3 · 420 ms');
    assert.equal(spin('airplay').hidden, !direct);
    assert.equal(spin('ma').hidden, direct);
    assert.ok(spin('direct-row').hidden && spin('time').hidden && spin('expiry').hidden);
    assert.ok(spin('stop').hidden && spin('stop').disabled && spin('persist').disabled);
    await spin('stop').click();
    await spin('persist').click();
    assert.equal(posts.length, 1);
    const tap = spin('earlier').click();
    assert.ok(spin('persist').disabled);
    await spin('persist').click();
    await tap;
    assert.ok(spin('persist').disabled);
    assert.match(spin('caption').textContent, /Vorschau/);
    assert.equal(posts.length, 2);
    status.sendspin.applied_ms = 430;
    await refresh();
    assert.ok(!spin('persist').disabled);
    spin('direct').checked = !direct;
    await spin('persist').click();
    assert.deepEqual(posts[2].body,
      {action: 'persist', revision: 7, session: 'session-one', seq: 2, delay_ms: 430, direct});
    assert.equal(spin('saved').textContent, 'Gespeichert · MP3 · 430 ms');
    await spin('later').click();
    await spin('reset').click();
    assert.equal(posts.at(-1).body.delay_ms, 430);
    assert.equal(posts.at(-1).body.action, 'tune');
  });
}

for (const running of [true, false]) {
  test('A waiting player can be disabled. Preserve the last saved value including zero, active=' + running, async () => {
    const {spin, posts, status, refresh} = await setup(profile({active: running, adjustable: false,
      saved_ms: 0, stage: 'Radio nicht erreichbar.'}), {reply(req, state) {
      Object.assign(state.sendspin, {persistent: false, active: false, direct: false, seq: 1});
      return {ok: true};
    }});
    await spin('disable').click();
    assert.equal(posts.length, 0);
    spin('toggle').click();
    assert.ok(spin('start').hidden && spin('stop').hidden && spin('persist').disabled);
    assert.ok(!spin('end').hidden && !spin('disable').disabled);
    await spin('disable').click();
    assert.deepEqual(posts[0].body, {action: 'disable', revision: 7, session: 'session-one', seq: 0});
    assert.ok(!spin('start').disabled && spin('end').hidden);
    assert.equal(spin('delay').value, 0);
    assert.equal(spin('codec').value, 'mp3');
    spin('delay').value = 321;
    status.revision++;
    await refresh();
    assert.equal(spin('delay').value, 321);
  });
}

test('A rejected save leaves the temporary test available without claiming permanent playback', async () => {
  const {spin, posts} = await setup(profile({persistent: false, direct: false,
    saved_ms: null, saved_codec: null}), {reply: () => ({ok: false, error: 'Speichern fehlgeschlagen'})});
  spin('toggle').click();
  await spin('persist').click();
  assert.equal(posts.length, 1);
  assert.equal(spin('error').textContent, 'Speichern fehlgeschlagen');
  assert.ok(!spin('error').hidden && !spin('expiry').hidden && !spin('stop').disabled);
  assert.ok(spin('saved').hidden && spin('end').hidden);
});

test('Paired Echo and radio replace both standalone routing hints until the group dissolves', async () => {
  const {status, spin, posts, refresh} = await setup(profile({paired: true}));
  assert.ok(!spin('paired').hidden && spin('airplay').hidden && spin('ma').hidden);
  status.sendspin.paired = false;
  await refresh();
  assert.ok(spin('paired').hidden && !spin('airplay').hidden && spin('ma').hidden);
  status.sendspin = active({paired: true, persistent: false});
  await refresh();
  assert.ok(!spin('paired').hidden && spin('airplay').hidden && spin('ma').hidden);
  assert.deepEqual(posts, []);
});

test('A tuning response without group metadata keeps the current pairing instructions', async () => {
  const {spin} = await setup(profile({paired: true}), {reply(req, status) {
    const data = accepted(req, status);
    delete data.sendspin.paired;
    return data;
  }});
  spin('toggle').click();
  await spin('earlier').click();
  assert.equal(spin('target').textContent, '430 ms');
  assert.ok(!spin('paired').hidden && spin('airplay').hidden && spin('ma').hidden);
});

test('Show requested live buffer and server lead only with numeric measurements', async () => {
  const {status, spin, posts, refresh} = await setup(profile({live_buffer_ms: 650, stats: {send_ahead_ms: 1234}}));
  assert.equal(spin('buffer').textContent, '650 ms');
  assert.equal(spin('lead').textContent, '1.234 ms');
  assert.ok(!spin('buffer-row').hidden && !spin('lead-row').hidden && !spin('lead-help').hidden);
  status.sendspin.stats.send_ahead_ms = 0;
  await refresh();
  assert.equal(spin('lead').textContent, '0 ms');
  status.sendspin.stats.send_ahead_ms = null;
  delete status.sendspin.live_buffer_ms;
  await refresh();
  assert.ok(spin('buffer-row').hidden && spin('lead-row').hidden && spin('lead-help').hidden);
  assert.deepEqual(posts, []);
});
