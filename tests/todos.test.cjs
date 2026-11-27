const { test } = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');

const appSource = () => fs.readFileSync(path.join(__dirname, '../src/supercodex/web/app.js'), 'utf8');

test('a pending todo with only a project exposes Start in the project detail row', () => {
  const source = appSource();
  const snapshot = {
    source: { canStartTodoInCodex: true },
    projects: [{ id: 'p1', name: 'Example', roots: ['/work/app'] }],
    sessions: [],
    todos: [{ id: 't1', projectId: 'p1', title: 'Plan export', sessionId: null, status: 'todo' }],
  };
  const context = vm.createContext({
    document: { querySelector: () => ({}), addEventListener() {}, body: { style: {} } },
    window: { addEventListener() {}, PulseHost: { request: () => new Promise(() => {}) } },
    location: { hash: '#todos' },
    PulseControls: { destroy() {} },
    URLSearchParams,
    setInterval() {},
    snapshot,
  });
  vm.runInContext(source, context);
  const html = vm.runInContext('state.data = snapshot; detailRow(["t", snapshot.todos[0]]);', context);

  assert.match(html, /data-action="start-todo" data-id="t1"/);
});

function loadApp(hash) {
  const app = { innerHTML: '', querySelectorAll: () => [] };
  const overlay = { innerHTML: '', children: [], querySelector: () => null, querySelectorAll: () => [] };
  const document = {
    querySelector: (selector) =>
      selector === '#app' ? app : selector === '#overlay' ? overlay : null,
    querySelectorAll: () => [],
    getElementById: () => null,
    addEventListener() {},
    activeElement: null,
    body: { style: {} },
  };
  const history = { calls: [], replaceState(...args) { this.calls.push(args); } };
  const context = vm.createContext({
    document,
    window: { addEventListener() {}, PulseHost: { request: () => new Promise(() => {}) }, scrollTo() {} },
    location: { hash },
    history,
    PulseBrand: { update() {} },
    PulseControls: { destroy() {}, mount() {}, focusable: () => [], setError() {}, validate: () => true, replaceOptions() {} },
    URLSearchParams,
    AbortController,
    setInterval() {},
    setTimeout,
    clearTimeout,
  });
  vm.runInContext(appSource(), context);
  return { context, app, overlay, history };
}

const unknownReadSnapshot = {
  source: {
    readStateAvailable: false,
    canStartTodoInCodex: false,
    updatedAt: 0,
    scope: '',
    sources: [],
    limitations: [],
  },
  unreadBadge: { known: false, count: null },
  projects: [
    {
      id: 'p1',
      name: 'Example',
      roots: ['/work/app'],
      pinned: false,
      unread: 0,
      unreadKnown: false,
      running: 0,
      todoCount: 0,
      sessionCount: 0,
      updatedAt: 0,
    },
  ],
  sessions: [],
  todos: [],
};

test('unknown read state avoids a false all-clear and shows the unknown review badge and project signal', () => {
  const { context } = loadApp('#overview');
  const html = vm.runInContext(
    '(() => { state.data = snapshot; state.project = null; state.filter = "all"; return inbox(); })()',
    Object.assign(context, { snapshot: unknownReadSnapshot }),
  );
  assert.doesNotMatch(html, /没有要你处理的事/);
  assert.match(html, /未读状态暂不可用/);
  assert.match(html, /<span class="tab-count[^"]*">—<\/span>/);
  assert.doesNotMatch(html, /data-filter="review"[^>]*is-zero/);
  assert.match(html, /data-state="unknown"/);
  assert.match(html, /未读未知/);

  const unreadCard = vm.runInContext(
    'projectCard({ ...snapshot.projects[0], unread: 2, unreadKnown: true }, [], 0)',
    context,
  );
  assert.match(unreadCard, /2 新结果/);
  assert.doesNotMatch(unreadCard, /2 待查看/);
});

test('a removed project route falls back to overview and drops the stale project argument', () => {
  const { context, app, history } = loadApp('#overview?project=gone&filter=running');
  const emptySnapshot = {
    source: {
      readStateAvailable: true,
      canStartTodoInCodex: false,
      updatedAt: 0,
      scope: '',
      sources: [],
      limitations: [],
    },
    unreadBadge: { known: true, count: 0 },
    projects: [],
    sessions: [],
    todos: [],
  };
  Object.assign(context, {
    emptySnapshot,
    presentSnapshot: {
      ...emptySnapshot,
      projects: [{ id: 'p1', name: 'Example', roots: ['/work/app'], pinned: false, unread: 0, unreadKnown: true, running: 0, todoCount: 0, sessionCount: 0, updatedAt: 0 }],
    },
  });
  const project = vm.runInContext(
    '(() => { state.data = emptySnapshot; state.filter = "running"; render(); return state.project; })()',
    context,
  );
  assert.equal(project, null);
  assert.deepEqual(history.calls[0], [null, '', '#overview?filter=running']);
  let header = app.innerHTML.match(/<button class="primary" data-action="new-todo"[^>]*>/)[0];
  assert.doesNotMatch(header, /data-project/);

  vm.runInContext('state.data = presentSnapshot; state.project = "p1"; render();', context);
  header = app.innerHTML.match(/<button class="primary" data-action="new-todo"[^>]*>/)[0];
  assert.match(header, /data-project="p1"/);
});

test('multi-agent overview tags non-Codex card rows and filters cleanly by source', () => {
  const { context } = loadApp('#overview');
  const multiSnapshot = {
    source: {
      readStateAvailable: true,
      canStartTodoInCodex: false,
      updatedAt: 1700000000,
      scope: '',
      sources: [
        { id: 'codex', label: 'Codex', ok: true, count: 1 },
        { id: 'qoder', label: 'Qoder', ok: true, count: 1 },
      ],
      limitations: [],
    },
    unreadBadge: { known: true, count: 0 },
    projects: [
      { id: 'p1', name: 'CodexApp', roots: ['/work/c'], pinned: false, unread: 0, unreadKnown: true, running: 0, todoCount: 0, sessionCount: 1, updatedAt: 200 },
      { id: 'p2', name: 'QoderApp', roots: ['/work/q'], pinned: false, unread: 0, unreadKnown: true, running: 0, todoCount: 0, sessionCount: 1, updatedAt: 100 },
    ],
    sessions: [
      { id: 'c1', projectId: 'p1', title: 'Codex chat', status: 'completed', updatedAt: 200, needsReview: false, agent: 'codex', agentLabel: 'Codex' },
      { id: 'qoder:q1', projectId: 'p2', title: 'Qoder chat', status: 'completed', updatedAt: 100, needsReview: false, agent: 'qoder', agentLabel: 'Qoder' },
    ],
    todos: [],
  };
  Object.assign(context, { multiSnapshot });

  const allHtml = vm.runInContext(
    '(() => { state.data = multiSnapshot; state.project = null; state.filter = "all"; state.agent = "all"; return inbox(); })()',
    context,
  );
  assert.match(allHtml, /class="tabs agent-tabs"/);
  assert.match(allHtml, /data-action="agent" data-agent="codex"/);
  assert.match(allHtml, /data-action="agent" data-agent="qoder"/);
  // Option B: Qoder card row gets a subtle tag; Codex card row stays untagged.
  const codexRow = vm.runInContext('cardRow(["s", multiSnapshot.sessions[0]])', context);
  const qoderRow = vm.runInContext('cardRow(["s", multiSnapshot.sessions[1]])', context);
  assert.doesNotMatch(codexRow, /row-agent/);
  assert.match(qoderRow, /<span class="row-agent">Qoder<\/span>/);

  const qoderOnlyHtml = vm.runInContext(
    '(() => { state.agent = "qoder"; return inbox(); })()',
    context,
  );
  assert.match(qoderOnlyHtml, /QoderApp/);
  assert.doesNotMatch(qoderOnlyHtml, /CodexApp/);

  // Single-agent mode hides the source switcher completely.
  const singleSnapshot = {
    ...multiSnapshot,
    sessions: [multiSnapshot.sessions[0]],
  };
  const singleHtml = vm.runInContext(
    '(() => { state.data = singleSnapshot; state.agent = "all"; return inbox(); })()',
    Object.assign(context, { singleSnapshot }),
  );
  assert.doesNotMatch(singleHtml, /agent-tabs/);
});
