import assert from 'node:assert/strict';
import test from 'node:test';
import { apiClient, BetterColabApiClient, effectiveBackend, setDesktopPort } from '../src/services/apiClient.ts';

test('only the managed port replaces default desktop endpoints', async (t) => {
  const origin = 'http://127.0.0.1:54321';
  const ticket = 'a'.repeat(32);
  const calls = [];
  t.mock.method(globalThis, 'fetch', async (url) => {
    calls.push(url);
    return Response.json({ticket, remainingSeconds: 30});
  });
  class Socket {
    constructor(url) { this.url = url; }
  }
  const original = globalThis.WebSocket;
  globalThis.WebSocket = Socket;
  t.after(() => { globalThis.WebSocket = original; });

  assert.equal(effectiveBackend('http://localhost:8765/'), 'http://localhost:8765');
  for (const invalid of [80, 65536, NaN, '54321']) assert.throws(() => setDesktopPort(invalid));
  setDesktopPort(54321);
  assert.throws(() => setDesktopPort(54322));
  await apiClient.health();
  apiClient.setBaseUrl('http://localhost:8765');
  await apiClient.accounts('list');
  await new BetterColabApiClient('http://127.0.0.1:8765/').health();
  const drive = await apiClient.driveBrowser('fixture');
  assert.equal(drive.url, origin + '/api/v1/colab/drive-browser/' + ticket);
  assert.equal(apiClient.connectWebSocket(() => {}).url, 'ws://127.0.0.1:54321/ws/events');
  assert.deepEqual(calls, ['health', 'accounts', 'health', 'colab/drive-browser']
    .map(path => origin + '/api/v1/' + path));

  const custom = new BetterColabApiClient('http://127.0.0.1:54322');
  assert.throws(() => custom.accounts('list'));
  assert.throws(() => custom.cloudInstances('fixture', 'fixture'));
  await custom.health();
  assert.equal(calls.at(-1), 'http://127.0.0.1:54322/api/v1/health');
});
