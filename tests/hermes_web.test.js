'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const hermes = require('../static/hermes-web.js');

test('branch target replaces the hub port and forces HTTP Hermes port 9120', () => {
  assert.equal(hermes.automaticHermesUrl({ swarm_mode: 'hub', central_hub_url: 'wss://hub.example:8765/ws/node' }), 'http://hub.example:9120/');
});

test('branch target preserves IPv6 host syntax while replacing port', () => {
  assert.equal(hermes.automaticHermesUrl({ swarm_mode: 'hub', central_hub_url: 'ws://[2001:db8::4]:8765/ws/node' }), 'http://[2001:db8::4]:9120/');
});

test('standalone and malformed hub config fall back to local Hermes', () => {
  assert.equal(hermes.automaticHermesUrl({ swarm_mode: 'standalone' }), 'http://127.0.0.1:9120/');
  assert.equal(hermes.automaticHermesUrl({ swarm_mode: 'hub', central_hub_url: 'bad url' }), 'http://127.0.0.1:9120/');
});

test('explicit override wins, while automatic hub changes remain dynamic', () => {
  assert.equal(hermes.resolveHermesUrl({ swarm_mode: 'hub', central_hub_url: 'ws://a:8765/ws/node' }, ''), 'http://a:9120/');
  assert.equal(hermes.resolveHermesUrl({ swarm_mode: 'standalone' }, 'https://manual.example/'), 'https://manual.example/');
  assert.equal(hermes.resolveHermesUrl({ swarm_mode: 'hub', central_hub_url: 'ws://b:8765/ws/node' }, ''), 'http://b:9120/');
});

test('framing fallback remains informative even when iframe load fires', () => {
  for (const lang of ['en', 'es']) {
    const text = hermes.frameNotice(lang);
    assert.match(text, /CSP|X-Frame-Options/);
    assert.match(text, /Open in browser|Abrir en navegador/);
  }
});

test('mixed content notice is bilingual', () => {
  assert.match(hermes.mixedContentNotice('en'), /HTTP.*secure page/);
  assert.match(hermes.mixedContentNotice('es'), /HTTP.*página segura/);
});
