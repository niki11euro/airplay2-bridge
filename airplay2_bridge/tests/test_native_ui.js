/* Verify native test actions and pairing in an isolated UI with a fake bridge. */
'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {join} = require('node:path');
const vm = require('node:vm');
const ui = name => readFileSync(join(__dirname, '../ui', name), 'utf8');

async function setup({protocol = 'https:', secure = true, reply, native, devices = []} = {}) {
  const nodes = {}, posts = [], cards = [];
  for (const [tag, id] of ui('index.html').matchAll(/<[^<>]+\bid="([^"]+)"[^>]*>/g)) {
    nodes[id] = {
      hidden: /\bhidden\b/.test(tag), disabled: /\bdisabled\b/.test(tag), dataset: {}, value: '',
      addEventListener(event, fn) { this[event] = fn; },
      setAttribute(key, value) { this[key] = value; }, querySelectorAll() { return []; }
    };
  }
  nodes.device.content = {firstElementChild: {cloneNode() {
    const buttons = {};
    return {
      remove() { cards.splice(cards.indexOf(this), 1); },
      querySelector(selector) { return buttons[selector] ??= {addEventListener() {}, setAttribute() {}}; },
      querySelectorAll() {
        return Array.from(ui('index.html').matchAll(/data-key="([^"]+)"/g), ([,key]) => ({dataset: {key}}));
      }
    };
  }}};
  nodes.devices.append = card => cards.push(card);
  const status = {revision: 7, devices, players: [], settings: {}, sendspin: {active: false}, native};
  const document = {getElementById: id => nodes[id], querySelector() { return null; },
    addEventListener(event, fn) { this[event] = fn; }};
  async function fetch(url, opts) {
    if (url === 'api/status') return {ok: true, json: async () => structuredClone(status)};
    const body = JSON.parse(opts.body);
    posts.push({url, method: opts.method, body, redirect: opts.redirect});
    return {ok: true, json: async () => reply?.(body, status) ?? {ok: true}};
  }
  vm.runInNewContext(ui('app.js'), {document, fetch, location: {protocol}, isSecureContext: secure,
    AbortController, setTimeout() {}, clearTimeout() {}});
  await new Promise(resolve => setImmediate(resolve));
  return {status, posts, nodes, cards, document, refresh: nodes.retry.click};
}

test('No automatic switch, idle guards, revision and restoration of controls', async () => {
  const {status, posts, nodes, refresh} = await setup({reply(body, s) {
    s.native.active = body.action === 'start';
    s.revision++;
  }});
  assert.ok(nodes.native.hidden);
  status.native = {available: false, active: false};
  await refresh();
  await nodes['native-start'].click();
  status.native.available = status.native.busy = true;
  await refresh();
  await nodes['native-start'].click();
  assert.deepEqual(posts, []);
  status.native.busy = false;
  await refresh();
  await nodes['native-start'].click();
  for (const id of ['new', 'settings', 'walk-bar', 'sendspin']) assert.ok(nodes[id].hidden);
  await nodes['sendspin-start'].click();
  await nodes['native-start'].click();
  assert.equal(posts.length, 1);
  status.native.available = false;  // stop must remain possible if a renderer goes offline
  await refresh();
  await nodes['native-stop'].click();
  assert.deepEqual(posts.map(p => p.body), [{action: 'start', revision: 7}, {action: 'stop', revision: 8}]);
  for (const id of ['new', 'settings', 'walk-bar', 'sendspin']) assert.ok(!nodes[id].hidden);
});

test('Radio-only fallback without direct mode hides Echo instructions', async () => {
  const {nodes} = await setup({native: null, devices: [{id: 'radio', name: 'Radio', active: false, latency_ms: 0}]});
  assert.ok(nodes.native.hidden);
  assert.ok(nodes['sendspin-echo'].hidden && nodes['sendspin-group'].hidden);
});

test('Pairing requires both HTTPS and a secure context, even with a forced click', async () => {
  for (const options of [{protocol: 'http:'}, {secure: false}]) {
    const {posts, nodes} = await setup({...options, native: {active: true, needs_pairing: true}});
    assert.ok(nodes['native-pairing'].hidden && nodes['native-token'].disabled);
    nodes['native-token'].value = 'example';
    await nodes['native-pair'].click();
    assert.deepEqual(posts, []);
  }
});

test('A running test can become the default during playback. Switching back requires idle players', async () => {
  const {status, posts, nodes, refresh} = await setup({
    native: {active: true, preferred: false, remaining_s: 500, ma_offsets: {echo: 37, radio: -428}},
    devices: [{id: 'echo', name: 'Test A', active: true, latency_ms: 0},
              {id: 'radio', name: 'Test B', active: false, latency_ms: 0}],
    reply(body, s) {
      s.native.preferred = s.native.active = body.action === 'prefer';
      s.native.remaining_s = 0;
      s.revision++;
    }
  });
  const prefer = nodes['native-prefer'], stop = nodes['native-stop'];
  assert.ok(!prefer.hidden && !prefer.disabled && stop.disabled);
  assert.match(nodes['native-badge'].textContent, /Noch 9 min/);
  await stop.click();
  await prefer.click();
  assert.equal(nodes['native-badge'].textContent, 'Dauerbetrieb');
  assert.equal(nodes['native-title'].textContent, 'Sendspin direkt');
  assert.match(nodes['native-help'].textContent, /getrennte Lautstärken.*Vorschau/);
  assert.match(nodes['native-profile'].textContent, /Test A \+37 ms.*Test B −428 ms/);
  assert.doesNotMatch(nodes.summary.textContent, /Test|Leerlauf/);
  assert.equal(stop.textContent, 'Zu Music Assistant wechseln');
  assert.ok(stop.disabled && prefer.hidden && prefer.disabled);
  await prefer.click();
  await stop.click();
  assert.deepEqual(posts.map(p => p.body), [{action: 'prefer', revision: 7}]);
  status.devices[0].active = false;
  await refresh();
  assert.equal(stop.disabled, false);
  await stop.click();
  assert.deepEqual(posts[1].body, {action: 'stop', revision: 8});
  assert.ok(stop.hidden && !nodes.sendspin.hidden && !nodes.settings.hidden);
});

test('Fallback allows a manual restart or disabling auto-start even if unavailable', async () => {
  const {status, posts, nodes, refresh} = await setup({
    native: {active: false, preferred: true, available: false, remaining_s: 0}
  });
  const start = nodes['native-start'], stop = nodes['native-stop'];
  assert.equal(nodes['native-badge'].textContent, 'Rückweg aktiv');
  assert.match(nodes['native-help'].textContent, /frei.*automatisch/);
  assert.ok(!start.hidden && start.disabled && !stop.disabled && !stop.hidden);
  assert.equal(stop.textContent, 'Automatischen Start deaktivieren');
  assert.doesNotMatch(nodes['native-profile'].textContent, /\d+ ms/);
  await start.click();
  await nodes['native-prefer'].click();
  await stop.click();
  status.native.available = true;
  status.revision++;
  await refresh();
  assert.ok(!start.disabled);
  await start.click();
  assert.deepEqual(posts.map(p => p.body), [{action: 'stop', revision: 7}, {action: 'start', revision: 8}]);
});

test('Older servers cannot receive prefer, and a rejected preference leaves the test running', async () => {
  const {status, posts, nodes, refresh} = await setup({native: {active: true, remaining_s: 120},
    reply: () => ({ok: false, error: 'Speicherung fehlgeschlagen.'})});
  const prefer = nodes['native-prefer'];
  assert.ok(prefer.hidden && prefer.disabled);
  await prefer.click();
  assert.equal(posts.length, 0);
  status.native.preferred = false;
  await refresh();
  await prefer.click();
  assert.equal(nodes['native-error'].textContent, 'Speicherung fehlgeschlagen.');
  assert.equal(nodes['native-badge'].textContent, 'Noch 2 min');
  assert.ok(!prefer.hidden && !prefer.disabled);
});

test('Pairing is opt-in. Clear the input on hide and submit, never reflect a rejected token', async () => {
  const {posts, nodes, document, status, refresh} = await setup({native: {active: true, needs_pairing: true},
    reply: body => ({ok: false, error: 'Rejected ' + body.token})});
  const token = nodes['native-token'], pair = nodes['native-pair'];
  assert.ok(!nodes['native-pairing'].hidden && pair.disabled);
  token.value = 'discard';
  document.hidden = true;
  document.visibilitychange();
  assert.equal(token.value, '');
  document.hidden = false;
  await refresh();
  token.value = ' example ';
  token.input();
  const result = pair.click();
  assert.equal(token.value, '');
  await pair.click();
  await result;
  assert.deepEqual(posts, [{url: 'api/native', method: 'POST', redirect: 'error',
    body: {action: 'pair', revision: 7, token: 'example'}}]);
  assert.doesNotMatch(nodes['native-error'].textContent, /example/);
  status.native.needs_pairing = false;
  await refresh();
  assert.ok(nodes['native-pairing'].hidden);
});

test('Radio only: show the DLNA route and the stored radio offset, never offer pairing', async () => {
  const {nodes, posts, cards, status, refresh} = await setup({
    native: {echo_enabled: false, active: true, preferred: true, radio: 'Bereit über DLNA',
      ma_offsets: {radio: -428}, echo: 'Verbindung getrennt', needs_pairing: true},
    devices: [{id: 'radio', name: 'Test B', online: true, ready: true, listen_reserve: 200}]
  });
  assert.equal(nodes.overview.textContent, '1 Gerät · 0 aktiv');
  assert.equal(nodes['native-status'].textContent, 'Test B · Bereit über DLNA');
  assert.match(nodes['native-help'].textContent, /Test B.*DLNA/);
  assert.match(nodes['native-profile'].textContent, /Test B −428 ms/);
  assert.ok(nodes['native-error'].hidden && nodes['native-pairing'].hidden && nodes['native-pair-info'].hidden);
  assert.ok(nodes['native-pair'].hidden && nodes['native-pair'].disabled && nodes['native-token'].disabled);
  assert.equal(cards[0].querySelector('[data-action="listen"]').disabled, false);
  nodes['native-token'].value = 'discard';
  await nodes['native-pair'].click();
  assert.deepEqual(posts, []);
  for (const [active, preferred] of [[false, true], [false, false], [true, false]]) {
    Object.assign(status.native, {active, preferred, available: true, remaining_s: 500});
    await refresh();
    assert.equal(nodes['native-token'].value, '');
    for (const field of ['help', 'badge', 'status', 'profile']) {
      assert.doesNotMatch(nodes['native-' + field].textContent, /beide|echo|Lautsprecher 1|Kopplung|getrennt/i);
    }
  }
});

test('Removing the Echo drops its card and group hints and keeps radio measurement in Music Assistant', async () => {
  const {nodes, cards, status, refresh} = await setup({
    native: {active: false, echo_enabled: true, needs_pairing: true},
    devices: [{id: 'echo', name: 'Test A'}, {id: 'radio', name: 'Test B', online: true, ready: true}]
  });
  const radioCard = cards[1];
  nodes['native-token'].value = 'discard';
  status.devices.shift();
  status.native.echo_enabled = false;
  status.sendspin = {active: true, persistent: true, paired: true, direct: true};
  await refresh();
  assert.equal(cards.length, 1);
  assert.equal(cards[0], radioCard);
  const meter = radioCard.querySelector('[data-action="meter"]');
  assert.ok(!meter.disabled && !meter.hidden && !nodes['walk-bar'].hidden && !nodes['walk-open'].disabled);
  assert.equal(nodes['native-token'].value, '');
  assert.ok(nodes['native-pairing'].hidden && nodes['native-pair'].hidden);
  assert.ok(nodes['sendspin-paired'].hidden && nodes['sendspin-echo'].hidden && !nodes['sendspin-airplay'].hidden);
  status.sendspin.direct = false;
  await refresh();
  assert.ok(nodes['sendspin-group'].hidden && !nodes['sendspin-ma'].hidden);
  status.native.echo_enabled = true;
  status.devices.push({id: 'echo', name: 'Test A'});
  await refresh();
  assert.ok(!nodes['native-pairing'].hidden && !nodes['sendspin-paired'].hidden && cards.length === 2);
});
