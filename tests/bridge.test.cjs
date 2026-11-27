const { test } = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');

const bridgeSource = () =>
  fs.readFileSync(path.join(__dirname, '../src/supercodex/web/mcp-bridge.js'), 'utf8');

function loadBridge({ failInitialize = false, timeoutInitialize = false, manualTimers = false } = {}) {
  const listeners = {};
  const messages = [];
  const timers = new Map();
  let initializeCount = 0;
  let timerSerial = 0;
  const host = {
    postMessage(message) {
      messages.push(message);
      if (!message.id) return;
      queueMicrotask(() => {
        if (message.method === 'ui/initialize') {
          initializeCount += 1;
          if (failInitialize && initializeCount === 1) {
            listeners.message({ source: host, data: { jsonrpc: '2.0', id: message.id, error: { message: 'host not ready' } } });
            return;
          }
          if (timeoutInitialize && initializeCount === 1) return;
        }
        listeners.message({
          source: host,
          data: {
            jsonrpc: '2.0',
            id: message.id,
            result: message.method === 'ui/initialize'
              ? { protocolVersion: '2026-01-26' }
              : {
                  structuredContent: message.params.name === 'dashboard_snapshot'
                    ? { projects: [], sessions: [], todos: [] }
                    : { ok: true },
                },
          },
        });
      });
    },
  };
  const win = { addEventListener: (name, fn) => { listeners[name] = fn; } };
  const context = vm.createContext({
    window: win,
    parent: host,
    setTimeout: manualTimers ? (fn) => {
      const id = ++timerSerial;
      timers.set(id, fn);
      return id;
    } : setTimeout,
    clearTimeout: manualTimers ? (id) => timers.delete(id) : clearTimeout,
    Map, Error, Promise, JSON, decodeURIComponent, Date,
  });
  vm.runInContext(bridgeSource(), context);
  return { win, messages, timers };
}

const initializeMessages = (messages) => messages.filter((message) => message.method === 'ui/initialize');

test('native MCP bridge initializes before tools and passes mutations without localhost requests', async () => {
  const { win, messages } = loadBridge();
  const initial = await win.PulseHost.request('/api/bootstrap');
  assert.equal(initial.token, 'mcp-host');
  assert.equal(initial.data.projects.length, 0);
  assert.equal(messages[0].method, 'ui/initialize');
  assert.equal(messages[0].params.appInfo.version, JSON.parse(fs.readFileSync(path.join(__dirname, '../plugin.json'), 'utf8')).version);
  assert.equal(messages[1].method, 'ui/notifications/initialized');
  const result = await win.PulseHost.request('/api/todo', { title: 'Follow up', projectId: 'p1' });
  assert.equal(result.ok, true);
  assert.equal(messages.at(-1).method, 'tools/call');
  assert.equal(messages.at(-1).params.name, 'dashboard_action');
  assert.equal(messages.at(-1).params.arguments.action, 'todo');
  assert.equal(messages.at(-1).params.arguments.values.title, 'Follow up');
});

test('bridge retries ui/initialize after the host rejects it', async () => {
  const { win, messages } = loadBridge({ failInitialize: true });
  await assert.rejects(win.PulseHost.request('/api/bootstrap'), /host not ready/);
  const retried = await win.PulseHost.request('/api/bootstrap');
  assert.equal(retried.token, 'mcp-host');
  assert.equal(retried.data.projects.length, 0);
  assert.equal(initializeMessages(messages).length, 2);
  assert.equal(messages.at(-1).method, 'tools/call');
});

test('only manual snapshot requests ask MCP to bypass the cache', async () => {
  const { win, messages } = loadBridge();
  await win.PulseHost.request('/api/snapshot');
  assert.equal(messages.at(-1).params.arguments.refresh, undefined);
  await win.PulseHost.request('/api/snapshot?refresh=1');
  assert.equal(messages.at(-1).params.name, 'dashboard_snapshot');
  assert.equal(messages.at(-1).params.arguments.refresh, true);
});

test('bridge retries ui/initialize after the first attempt times out', async () => {
  const { win, messages, timers } = loadBridge({ timeoutInitialize: true, manualTimers: true });
  const first = win.PulseHost.request('/api/bootstrap');
  const rejected = assert.rejects(first, /连接超时/);
  await new Promise((resolve) => setImmediate(resolve));
  [...timers.values()].forEach((fire) => fire());
  await rejected;
  const retried = await win.PulseHost.request('/api/bootstrap');
  assert.equal(retried.token, 'mcp-host');
  assert.equal(initializeMessages(messages).length, 2);
  assert.equal(messages.at(-1).method, 'tools/call');
});
