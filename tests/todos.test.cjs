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
  const location = { hash };
  const history = {
    calls: [],
    replaceState(...args) {
      this.calls.push(args);
      location.hash = args[2];
    },
  };
  const context = vm.createContext({
    document,
    window: { addEventListener() {}, PulseHost: { request: () => new Promise(() => {}) }, scrollTo() {} },
    location,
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
  return { context, app, overlay, history, location };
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
    source: { ...multiSnapshot.source, sources: [multiSnapshot.source.sources[0]] },
    sessions: [multiSnapshot.sessions[0]],
  };
  const singleHtml = vm.runInContext(
    '(() => { state.data = singleSnapshot; state.agent = "all"; return inbox(); })()',
    Object.assign(context, { singleSnapshot }),
  );
  assert.doesNotMatch(singleHtml, /agent-tabs/);
});

function mixedProjectSnapshot() {
  const now = Math.floor(Date.now() / 1000);
  const chat = (id, title, status, extra = {}) => ({
    id, projectId: 'p1', title, status, updatedAt: now, agent: 'codex',
    unreadKnown: true, needsReview: false, ...extra,
  });
  return {
    ...unknownReadSnapshot,
    source: {
      ...unknownReadSnapshot.source,
      readStateAvailable: true,
      sources: [
        { id: 'codex', label: 'Codex', ok: true, count: 3 },
        { id: 'qoder', label: 'Qoder', ok: true, count: 1 },
      ],
    },
    projects: [{
      ...unknownReadSnapshot.projects[0],
      unread: 1, failed: 1, running: 1, todoCount: 1, sessionCount: 4, updatedAt: now, unreadKnown: true,
    }],
    sessions: [
      chat('c1', 'Codex unread', 'completed', { needsReview: true }),
      chat('c2', 'Codex failed', 'failed'),
      chat('c3', 'Codex running', 'running'),
      chat('qoder:q1', 'Qoder completed', 'completed', {
        agent: 'qoder', agentLabel: 'Qoder', updatedAt: now - 610, unreadKnown: false,
      }),
    ],
    todos: [{ id: 't1', projectId: 'p1', sessionId: 'c1', title: 'Codex linked todo', status: 'todo' }],
  };
}

function renderSnapshot(context, snapshot) {
  context.snapshot = snapshot;
  vm.runInContext('state.data = snapshot; render();', context);
}

test('Qoder cards and headline count only source-scoped activity within a mixed project', () => {
  const { context, app, location } = loadApp('#overview?agent=qoder');
  const snapshot = mixedProjectSnapshot();
  // Sessions can identify sources even when metadata omits them.
  snapshot.source.sources.pop();
  renderSnapshot(context, snapshot);
  assert.match(app.innerHTML, /data-agent="qoder"[^>]*aria-pressed="true"/);
  assert.match(app.innerHTML, /class="headline">没有要你处理的事/);
  assert.match(app.innerHTML, /class="project-card" data-state="quiet"/);
  assert.match(app.innerHTML, /1 条会话 · 10 分钟前/);
  assert.match(app.innerHTML, /Qoder completed/);
  assert.doesNotMatch(app.innerHTML, /Codex (unread|failed|running|linked todo)|class="signal /);

  const [qoder] = snapshot.sessions.slice(-1);
  snapshot.sessions.push({ ...qoder, id: 'qoder:q2', title: 'Qoder running', status: 'running' });
  renderSnapshot(context, snapshot);
  assert.match(app.innerHTML, /class="headline">1 个会话正在运行/);
  assert.match(app.innerHTML, /class="project-card" data-state="running"/);
  assert.match(app.innerHTML, /class="signal running"[^>]*data-filter="running">1 运行中/);

  snapshot.sessions.push({
    ...qoder, id: 'qoder:q3', title: 'Qoder failed', status: 'failed', updatedAt: Date.now() / 1000,
  });
  renderSnapshot(context, snapshot);
  assert.match(app.innerHTML, /class="headline">有 1 件事等你处理/);
  assert.match(app.innerHTML, /class="signal failed"[^>]*data-filter="review">1 运行失败/);
  vm.runInContext('route("overview", "p1", "review"); readRoute(); render();', context);
  assert.equal(location.hash, '#overview?project=p1&filter=review&agent=qoder');
  assert.match(app.innerHTML, /Qoder failed/);
  assert.doesNotMatch(app.innerHTML, /Codex failed/);
});

test('project todo view keeps quick-added unlinked todos and matching linked todos under Qoder', () => {
  const { context, app } = loadApp('#overview?project=p1&filter=todo&agent=qoder');
  const snapshot = mixedProjectSnapshot();
  renderSnapshot(context, snapshot);
  assert.match(app.innerHTML, /id="quick-add"/);
  assert.match(app.innerHTML, /没有待办/);
  const todo = { projectId: 'p1', status: 'todo', createdAt: 1 };
  snapshot.todos.push(
    { ...todo, id: 't2', sessionId: null, title: 'Quick-added project todo' },
    { ...todo, id: 't3', sessionId: '', title: 'Project todo with empty link' },
    { ...todo, id: 't4', sessionId: 'qoder:q1', title: 'Qoder linked todo' },
    { ...todo, id: 't5', sessionId: null, title: 'Done project todo', status: 'done' },
  );
  renderSnapshot(context, snapshot);
  assert.match(app.innerHTML, /Quick-added project todo/);
  assert.match(app.innerHTML, /Project todo with empty link/);
  assert.match(app.innerHTML, /Qoder linked todo/);
  assert.match(app.innerHTML, /已完成的待办 1/);
  assert.doesNotMatch(app.innerHTML, /Codex linked todo/);

  vm.runInContext('route("overview", null, "todo"); readRoute(); render();', context);
  assert.match(app.innerHTML, /class="headline">有 3 件事等你处理/);
  assert.match(app.innerHTML, /class="project-card" data-state="todo"/);
  assert.match(app.innerHTML, /class="signal todo"[^>]*>3 待办/);
});

test('a non-Codex scope has a zero review count and a source-appropriate empty message', () => {
  const snapshot = mixedProjectSnapshot();
  snapshot.source.readStateAvailable = false;
  snapshot.projects[0].unreadKnown = false;
  const selected = loadApp('#overview?filter=review&agent=qoder');
  renderSnapshot(selected.context, snapshot);
  assert.match(selected.app.innerHTML, /没有待查看的结果/);
  assert.doesNotMatch(selected.app.innerHTML, /未读状态暂不可用|无法读取桌面未读状态|>—<|未读未知/);

  const pure = loadApp('#overview');
  renderSnapshot(pure.context, {
    ...snapshot,
    source: { ...snapshot.source, sources: [snapshot.source.sources[1]] },
    projects: [{ ...snapshot.projects[0], unread: 0, unreadKnown: true, failed: 0, running: 0, todoCount: 0, sessionCount: 1 }],
    sessions: snapshot.sessions.filter((s) => s.agent === 'qoder'),
    todos: [],
  });
  assert.match(pure.app.innerHTML, /class="headline">没有要你处理的事/);
  assert.doesNotMatch(pure.app.innerHTML, /未读状态暂不可用|>—</);
});

test('a selected Qoder source survives an outage reported only in source metadata', () => {
  const { context, app, history, location } = loadApp('#overview?agent=qoder');
  const snapshot = mixedProjectSnapshot();
  renderSnapshot(context, snapshot);
  assert.match(app.innerHTML, /Qoder completed/);
  renderSnapshot(context, {
    ...snapshot,
    source: {
      ...snapshot.source,
      sources: [snapshot.source.sources[0], { id: 'qoder', label: 'Qoder', ok: false }],
    },
    sessions: snapshot.sessions.filter((s) => s.agent === 'codex'),
  });
  assert.match(app.innerHTML, /data-agent="qoder"[^>]*aria-pressed="true"/);
  assert.match(app.innerHTML, /这里还没有会话或待办/);
  assert.doesNotMatch(app.innerHTML, /Codex (unread|failed|running|linked todo)/);
  assert.equal(location.hash, '#overview?agent=qoder');
  assert.equal(history.calls.length, 0);
  renderSnapshot(context, snapshot);
  assert.match(app.innerHTML, /Qoder completed/);
});

test('loading an invalid agent parameter normalizes both state and URL while preserving the project and filter', () => {
  const { context, app, history, location } = loadApp('#overview?project=p1&filter=running&agent=nope');
  renderSnapshot(context, mixedProjectSnapshot());
  assert.equal(vm.runInContext('state.agent', context), 'all');
  assert.deepEqual(history.calls, [[null, '', '#overview?project=p1&filter=running']]);
  assert.match(app.innerHTML, /Codex running/);
  vm.runInContext('state.agent = "nope"; route("overview");', context);
  assert.equal(location.hash, '#overview');
});

test('unavailable projects keep todos visible and retain the editable detail route', () => {
  const snapshot = mixedProjectSnapshot();
  snapshot.source.canStartTodoInCodex = true;
  snapshot.source.sources[1].ok = false;
  snapshot.sessions = [];
  const unavailable = {
    roots: [], unavailable: true, unread: 0, unreadKnown: true, running: 0, failed: 0, sessionCount: 0,
  };
  Object.assign(snapshot.projects[0], unavailable);
  snapshot.projects.push({ ...snapshot.projects[0], id: 'p2', name: 'Archive', todoCount: 0 });
  snapshot.todos.push({ id: 'finished', title: 'Past work', projectId: 'p2', status: 'done' });

  const { context, app, history, location } = loadApp('#overview?filter=todo&agent=qoder');
  renderSnapshot(context, snapshot);
  assert.match(app.innerHTML, /有 1 件事等你处理/);
  assert.match(app.innerHTML, /Codex linked todo/);
  assert.match(app.innerHTML, /data-id="p2" data-filter="todo"/);
  assert.match(app.innerHTML, /项目暂不可用/);
  assert.doesNotMatch(app.innerHTML, /data-action="pin"|data-action="open"|\/work\/app/);

  vm.runInContext('route("overview", "p1", "todo"); readRoute(); render();', context);
  assert.equal(location.hash, '#overview?project=p1&filter=todo&agent=qoder');
  assert.equal(history.calls.length, 0);
  assert.match(app.innerHTML, /data-action="edit-todo" data-id="t1"/);
  assert.match(app.innerHTML, /data-action="toggle-todo" data-id="t1"/);
  assert.doesNotMatch(app.innerHTML, /quick-add|data-action="start-todo"/);
});

test('completed todos show 30, expand by 40, and reset on filter change', async () => {
  const { context, app } = loadApp('#overview?project=p1&filter=todo');
  const snapshot = mixedProjectSnapshot();
  snapshot.todos = Array.from({ length: 75 }, (_, i) => ({
    id: `done-${i}`, title: `Done todo ${i}`, projectId: 'p1', status: 'done', updatedAt: i,
  }));
  renderSnapshot(context, snapshot);
  const click = (action, filter) => {
    context.button = { dataset: { action, filter } };
    return vm.runInContext('actionClick({target: {closest: () => button}})', context);
  };
  const count = () => (app.innerHTML.match(/data-action="edit-todo" data-id="done-/g) || []).length;
  assert.equal(count(), 0);
  await click('toggle-done');
  assert.equal(count(), 30);
  assert.match(app.innerHTML, /再显示 40 条/);
  await click('more-done');
  assert.equal(count(), 70);
  assert.match(app.innerHTML, /再显示 5 条/);
  await click('more-done');
  assert.equal(count(), 75);
  assert.doesNotMatch(app.innerHTML, /data-action="more-done"/);
  await click('filter', 'all');
  await click('filter', 'todo');
  await click('toggle-done');
  assert.equal(count(), 30);
});
