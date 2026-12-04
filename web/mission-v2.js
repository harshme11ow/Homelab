'use strict';

const api = '/api/mission-control/v2/';
const get = id => document.getElementById(id);
const labels = { awaiting_review: 'Awaiting review', cancel_requested: 'Cancellation requested', preparing: 'Preparing workspace' };
const stateLabel = value => labels[value] || (value ? value[0].toUpperCase() + value.slice(1) : 'Unavailable');
const date = value => value ? new Date(value * 1000).toLocaleString() : '—';
const units = new Intl.NumberFormat();
const activeStates = ['assigned', 'preparing', 'running', 'testing', 'cancel_requested'];
let key = '';
let overview = null;
let selected = '';
let detail = null;
let cursor = 0;
let events = [];
let pausedDisplay = false;
let older = [];
let nextHistory = null;
let pending = false;
let loading = false;
let draftRequest = null;
let currentView = 'overview';

function element(tag, label, className) {
  const node = document.createElement(tag);
  if (label != null) node.textContent = label;
  if (className) node.className = className;
  return node;
}

function operator(label, action) {
  const button = element('button', label, 'lab-button');
  button.type = 'button';
  button.addEventListener('click', action);
  return button;
}

async function request(route, body) {
  const options = { headers: { 'X-HomeLab-Admin': key }, cache: 'no-store', signal: AbortSignal.timeout(9500) };
  if (body !== undefined) {
    options.method = 'POST';
    options.headers['Content-Type'] = 'application/json';
    options.body = JSON.stringify(body);
  }
  const response = await fetch(api + route, options);
  const data = await response.json();
  if (!response.ok) throw Error(data.error || 'Mission Control request failed.');
  return data;
}

function writeStatus(message) { get('mission-status').textContent = message; }

async function act(fn) {
  if (pending) return;
  pending = true;
  try {
    await fn();
    await refresh();
  } catch (error) {
    writeStatus(error.message);
  } finally {
    pending = false;
  }
}

function reading(target, items) {
  target.replaceChildren(...items.map(([label, value]) => {
    const node = element('div');
    node.append(element('dt', label), element('dd', value ?? '—'));
    return node;
  }));
}

function summaryList(target, rows, empty) {
  target.replaceChildren(...(rows.length ? rows : [element('li', empty)]));
}

function missionItem(task) {
  const item = element('li');
  const stack = element('div');
  const label = element('a', task.title, 'text-link');
  label.href = '#mission/' + task.id;
  stack.append(label, element('p', [task.project, task.archived ? 'Archived' : stateLabel(task.state), date(task.updated)].join(' · '),
    'mission-list-meta'));
  item.append(stack);
  return item;
}

function fillSelect(select, rows, empty, selectedValue = select.value) {
  select.replaceChildren(...rows.map(([value, label]) => new Option(label, value)));
  if (empty) select.prepend(new Option(empty, ''));
  if (Array.from(select.options).some(option => option.value === selectedValue)) select.value = selectedValue;
}

function renderPreferred() {
  if (!overview) return;
  const allowed = overview.projects.find(project => project.id === get('mission-project').value)?.allowed || [];
  fillSelect(get('mission-worker'), overview.workers.filter(worker => allowed.includes(worker.id))
    .map(worker => [worker.id, worker.name]), 'Any approved worker');
}

function availableText(value) {
  return Number.isFinite(value) ? (value / (1024 ** 3)).toFixed(1) + ' GiB' : '—';
}

function renderOverview() {
  const { missions, workers, projects, counts, queue } = overview;
  const active = activeStates.reduce((count, state) => count + (counts[state] || 0), 0);
  const rate = queue.rate_until > Date.now() / 1000;
  const dispatch = queue.paused ? 'Dispatch paused.' : rate ? 'Provider cooldown until ' + date(queue.rate_until) : 'Dispatch available.';
  get('dispatch-status').textContent = dispatch;
  get('queue-settings').textContent = dispatch;
  get('toggle-queue').textContent = queue.paused ? 'Resume dispatch' : 'Pause dispatch';
  const tokens = overview.usage || {};
  reading(get('mission-counts'), [
    ['Online workers', workers.filter(worker => worker.online).length], ['Active missions', active],
    ['Queued', counts.queued || 0], ['Awaiting review', counts.awaiting_review || 0],
    ['Input tokens (30 days)', tokens.input_tokens == null ? '—' : units.format(tokens.input_tokens)],
    ['Output tokens (30 days)', tokens.output_tokens == null ? '—' : units.format(tokens.output_tokens)]
  ]);
  get('fleet').replaceChildren(...(workers.length ? workers.map(worker => {
    const card = element('article');
    card.dataset.online = String(worker.online);
    card.append(element('strong', worker.name), element('p', worker.status),
      element('small', worker.mission ? 'Mission ' + worker.mission.slice(0, 10) : worker.demo ? 'Development mock' : worker.os || 'Awaiting status'));
    return card;
  }) : [element('p', 'Enroll a worker to begin.')]));
  summaryList(get('recent-missions'), missions.filter(item => !item.archived).slice(0, 6).map(missionItem), 'No missions yet.');
  summaryList(get('mission-list'), missions.filter(item => !item.archived).map(missionItem), 'No active or recent missions.');
  summaryList(get('review-list'), missions.filter(item => !item.archived && item.state === 'awaiting_review').map(missionItem), 'No recent missions await review.');
  summaryList(get('mission-history'), [...missions, ...older.filter(item => !missions.some(current => current.id === item.id))].map(missionItem),
    'No history yet.');
  get('older-missions').hidden = !nextHistory;
  summaryList(get('worker-list'), workers.map(worker => {
    const item = element('li');
    const info = element('div');
    const stats = [
      worker.id, worker.status, worker.demo ? 'Development mock' : worker.auth || 'No authentication report',
      worker.hostname, worker.os, worker.cpu_name, worker.cli_version,
      worker.cpu_percent == null ? '' : 'CPU ' + worker.cpu_percent + '%',
      'Available RAM ' + availableText(worker.ram_available), 'Free storage ' + availableText(worker.storage_free),
      worker.last_seen ? 'Last contact ' + date(worker.last_seen) : 'Awaiting first heartbeat', worker.error
    ].filter(Boolean);
    info.append(element('strong', worker.name), element('p', stats.join(' · '), 'mission-list-meta'));
    if (worker.mission) {
      const link = element('a', 'View running mission', 'text-link');
      link.href = '#mission/' + worker.mission;
      info.append(link);
    }
    const actions = element('div', null, 'mission-actions');
    actions.append(operator(worker.paused ? 'Resume' : 'Pause', () => manageWorker(worker, worker.paused ? 'resume' : 'pause')),
      operator(worker.enabled ? 'Disable' : 'Enable', () => manageWorker(worker, worker.enabled ? 'disable' : 'enable')),
      operator('Rotate credential', () => manageWorker(worker, 'rotate')),
      operator('Revoke', () => manageWorker(worker, 'revoke')));
    item.append(info, actions);
    return item;
  }), 'No workers enrolled.');
  summaryList(get('project-list'), projects.map(project => {
    const item = element('li');
    const info = element('div');
    info.append(element('strong', project.name),
      element('p', [project.id, project.branch, project.base, project.allowed.join(', ')].join(' · '), 'mission-list-meta'));
    if (project.description) info.append(element('p', project.description));
    item.append(info, operator('Edit', () => {
      for (const name of ['id', 'name', 'url', 'branch', 'base', 'model', 'description', 'instructions', 'restrictions']) {
        get('save-project').elements[name].value = project[name];
      }
      get('save-project').elements.allowed.value = project.allowed.join(', ');
      get('save-project').scrollIntoView();
    }));
    return item;
  }), 'No approved repositories.');
  fillSelect(get('mission-project'), projects.map(project => [project.id, project.name]), 'Select a project');
  renderPreferred();
}

function manageWorker(worker, action) {
  if (['rotate', 'revoke'].includes(action) && !window.confirm(stateLabel(action) + ' the credential for ' + worker.name + '?')) return;
  act(async () => {
    displayCredential(await request('workers', { id: worker.id, action }));
    writeStatus('Worker settings saved.');
  });
}

function displayCredential(result) {
  get('credential-panel').hidden = !result.credential;
  get('issued-credential').value = result.credential || '';
}

function selectedEvents() {
  const kind = get('event-kind').value;
  const search = get('event-search').value.trim().toLowerCase();
  return events.filter(row => (!kind || kind === row.kind) && (!search || row.message.toLowerCase().includes(search)));
}

function eventText(row) { return [date(row.at), row.kind.toUpperCase(), row.message].join('  '); }

function renderEvents() {
  const output = get('mission-events');
  const scroll = output.scrollTop;
  const filtered = selectedEvents();
  output.replaceChildren(...(filtered.length ? filtered.map(row => {
    const line = element('li', eventText(row));
    line.dataset.kind = row.kind;
    return line;
  }) : [element('li', 'No matching execution events.')]));
  output.scrollTop = get('auto-scroll').checked ? output.scrollHeight : scroll;
}

function missionAction(action, confirmMessage, extra = {}) {
  if (confirmMessage && !window.confirm(confirmMessage)) return;
  const id = selected;
  act(async () => {
    const result = await request('mission/' + id, { action, confirm: true, ...extra });
    writeStatus(stateLabel(action) + ' recorded.');
    if (result.id !== id) location.hash = 'mission/' + result.id;
  });
}

function renderDetail() {
  const { mission: task, attempts } = detail;
  const attempt = attempts[0];
  const result = attempt?.result;
  const duration = attempt?.started
    ? units.format(Math.max(0, Math.round((attempt.finished || Date.now() / 1000) - attempt.started))) + ' s' : '—';
  get('detail-title').textContent = task.title;
  get('detail-state').textContent = [stateLabel(task.state), task.archived ? 'Archived' : null,
    result?.demo ? 'Development mock' : null].filter(Boolean).join(' · ');
  reading(get('detail-metrics'), [
    ['Project', task.project], ['Base commit', task.base], ['Worker', attempt?.worker || task.preferred],
    ['Branch', result?.branch], ['Mode', stateLabel(task.options.mode)], ['Model', task.options.model || 'CLI default'],
    ['Reasoning effort', task.options.effort || 'CLI default'], ['Runtime', duration],
    ['Session', result?.session || '—'], ['Exit code', attempt?.exit_code],
    ['Input tokens', result?.usage.input_tokens], ['Cached input tokens', result?.usage.cached_input_tokens],
    ['Output tokens', result?.usage.output_tokens], ['Reasoning output tokens', result?.usage.reasoning_output_tokens],
    ['Files changed', result?.files.length], ['Last status update', date(task.updated)],
    ['Most recent event', date(events.at(-1)?.at)]
  ]);
  const controls = get('detail-actions');
  controls.replaceChildren(operator('Duplicate as draft', () => missionAction('duplicate')));
  if (!task.archived && task.state === 'draft') controls.append(operator('Dispatch draft', () => missionAction('dispatch', 'Dispatch this saved mission?')));
  if (!task.archived && ['draft', 'queued', ...activeStates.slice(0, -1)].includes(task.state)) {
    controls.append(operator('Cancel', () => missionAction('cancel', 'Cancel this mission?')));
  }
  if (!task.archived && ['failed', 'interrupted', 'blocked', 'cancelled'].includes(task.state)) {
    controls.append(operator('Retry', () => missionAction('retry',
      'Start a separate attempt? Confirm the old worker has stopped before retrying.')));
  }
  if (!task.archived && ['completed', 'failed', 'blocked', 'interrupted', 'cancelled', 'rejected'].includes(task.state)) {
    controls.append(operator('Archive', () => missionAction('archive', 'Archive this mission?')));
  }
  get('detail-result').hidden = !result;
  if (!result) return;
  get('detail-prompt').textContent = task.prompt;
  get('result-summary').textContent = result.summary || 'No final agent response.';
  get('result-tests').textContent = result.tests || 'No test evidence captured.';
  get('result-error').textContent = result.error;
  get('result-stats').textContent = result.stats || 'No recorded file changes.';
  get('result-files').replaceChildren(...result.files.map(file => element('li', file)));
  get('result-patch').textContent = result.patch;
  get('diff-warning').textContent = result.diff_truncated ? 'Preview limit reached. Inspect the full diff on the worker before approval.' : '';
  get('download-patch').hidden = !result.patch || result.diff_truncated;
  const reviews = get('review-actions');
  reviews.replaceChildren();
  if (task.state === 'awaiting_review' && !task.archived) {
    const target = { attempt: attempt.id, digest: attempt.digest };
    reviews.append(operator('Approve result', () => missionAction('approve', 'Approve this reviewed result?', target)),
      operator('Reject result', () => missionAction('reject', 'Reject this reviewed result?', target)),
      operator('Request revision', () => {
        const notes = window.prompt('What should the next attempt change?');
        if (notes?.trim()) missionAction('revision', undefined, { notes, ...target });
      }));
  }
}

async function refreshDetail() {
  const id = selected;
  if (!id || pausedDisplay) return;
  const first = !detail;
  let snapshot = await request('mission/' + id + '?after=' + cursor + '&result=' + (first ? '1' : '0'));
  if (selected !== id) return;
  const previous = new Map((detail?.attempts || []).map(attempt => [attempt.id, attempt]));
  if (!first && snapshot.attempts.some(attempt => attempt.digest && previous.get(attempt.id)?.digest !== attempt.digest)) {
    snapshot = await request('mission/' + id + '?after=' + cursor + '&result=1');
    if (selected !== id) return;
  } else if (!first) {
    for (const attempt of snapshot.attempts) if (attempt.digest) attempt.result = previous.get(attempt.id)?.result;
  }
  detail = snapshot;
  events = [...events, ...snapshot.events].slice(-360);
  cursor = snapshot.event_cursor;
  renderDetail();
  renderEvents();
}

async function refreshUsage() {
  const dimension = get('usage-group').value;
  const data = await request('usage?by=' + encodeURIComponent(dimension));
  if (currentView !== 'usage' || dimension !== get('usage-group').value) return;
  summaryList(get('usage-list'), data.map(row => {
    const item = element('li');
    const text = element('div');
    const number = value => value == null ? '—' : units.format(Math.round(value));
    text.append(element('strong', row.label), element('p', [
      number(row.attempts) + ' attempts', number(row.failed) + ' failed or interrupted',
      number(row.seconds) + ' seconds', 'Input ' + number(row.input_tokens),
      'Cached ' + number(row.cached_input_tokens), 'Output ' + number(row.output_tokens)
    ].join(' · '), 'mission-list-meta'));
    item.append(text);
    return item;
  }), 'No mission usage has been recorded.');
}

function route() {
  const fragment = location.hash.slice(1) || 'overview';
  const match = /^mission\/([a-f0-9]{32})$/.exec(fragment);
  const view = match ? 'detail' : (['overview', 'missions', 'workers', 'projects', 'reviews', 'history', 'settings', 'usage'].includes(fragment)
    ? fragment : 'overview');
  currentView = view;
  const next = match?.[1] || '';
  if (selected !== next) {
    selected = next;
    detail = null;
    cursor = 0;
    events = [];
    pausedDisplay = false;
    get('pause-events').textContent = 'Pause display';
  }
  for (const panel of document.querySelectorAll('[data-view]')) panel.hidden = panel.dataset.view !== view;
  for (const link of document.querySelectorAll('.mission-navigation a')) {
    if (link.hash === '#' + view) link.setAttribute('aria-current', 'page');
    else link.removeAttribute('aria-current');
  }
}

async function refresh() {
  if (!key || document.hidden || loading) return;
  loading = true;
  try {
    if (selected) {
      await refreshDetail();
    } else if (currentView === 'usage') {
      await refreshUsage();
    } else {
      overview = await request('overview');
      if (!older.length) nextHistory = overview.next;
      renderOverview();
    }
  } catch (error) {
    writeStatus(error.message);
  } finally {
    loading = false;
  }
}

get('unlock').addEventListener('submit', event => {
  event.preventDefault();
  key = get('admin-key').value;
  act(async () => {
    overview = await request('overview');
    nextHistory = overview.next;
    get('admin-key').value = '';
    get('unlock').hidden = true;
    get('mission-console').hidden = false;
    writeStatus('');
    renderOverview();
    route();
  });
});
get('lock-console').addEventListener('click', () => location.reload());
get('mission-project').addEventListener('change', renderPreferred);
get('new-mission').addEventListener('input', () => { draftRequest = null; });
get('new-mission').addEventListener('submit', event => {
  event.preventDefault();
  const form = event.currentTarget;
  const input = Object.fromEntries(new FormData(form));
  const draft = event.submitter?.value === 'draft';
  if (!draft && !window.confirm('Queue this mission for an approved worker?')) return;
  const requestId = draftRequest || crypto.randomUUID().replaceAll('-', '');
  draftRequest = requestId;
  act(async () => {
    const result = await request('missions', { ...input, request_id: requestId, draft, confirm: !draft,
      runtime: Number(input.runtime) * 60, priority: Number(input.priority),
      scheduled: input.scheduled ? Math.floor(new Date(input.scheduled).getTime() / 1000) : 0,
      tests: form.elements.tests.checked, review: form.elements.review.checked, notify: form.elements.notify.checked });
    draftRequest = null;
    form.reset();
    writeStatus(draft ? 'Draft saved.' : 'Mission queued.');
    location.hash = 'mission/' + result.id;
  });
});
get('save-project').addEventListener('submit', event => {
  event.preventDefault();
  const data = Object.fromEntries(new FormData(event.currentTarget));
  data.allowed = data.allowed.split(',').map(item => item.trim()).filter(Boolean);
  act(async () => { await request('projects', data); writeStatus('Project saved.'); });
});
get('enroll-worker').addEventListener('submit', event => {
  event.preventDefault();
  const data = Object.fromEntries(new FormData(event.currentTarget));
  act(async () => { displayCredential(await request('workers', { ...data, action: 'enroll' })); writeStatus('Worker credential issued.'); });
});
get('toggle-queue').addEventListener('click', () => act(async () => {
  if (overview) {
    const paused = !overview.queue.paused;
    await request('queue', { paused });
    writeStatus(paused ? 'Dispatch paused.' : 'Dispatch resumed.');
  }
}));
get('older-missions').addEventListener('click', () => act(async () => {
  if (nextHistory) {
    const page = await request('overview?before=' + encodeURIComponent(nextHistory));
    older = [...older, ...page.missions];
    nextHistory = page.next;
    renderOverview();
  }
}));
get('event-search').addEventListener('input', renderEvents);
get('usage-group').addEventListener('change', () => refreshUsage().catch(error => writeStatus(error.message)));
get('event-kind').addEventListener('change', renderEvents);
get('pause-events').addEventListener('click', () => {
  pausedDisplay = !pausedDisplay;
  get('pause-events').textContent = pausedDisplay ? 'Resume display' : 'Pause display';
  if (!pausedDisplay) refresh();
});
get('copy-events').addEventListener('click', () => {
  navigator.clipboard.writeText(selectedEvents().map(eventText).join('\n'))
    .then(() => writeStatus('Copied the filtered events.'), () => writeStatus('Clipboard access is unavailable.'));
});
get('download-patch').addEventListener('click', () => {
  const result = detail?.attempts[0]?.result;
  if (!result?.patch || result.diff_truncated) return;
  const url = URL.createObjectURL(new Blob([result.patch], { type: 'text/plain' }));
  const link = element('a');
  link.href = url;
  link.download = 'mission-' + selected.slice(0, 12) + '-sanitized.patch';
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 2000);
});
window.addEventListener('hashchange', () => { route(); refresh(); });
document.addEventListener('visibilitychange', () => { if (!document.hidden) refresh(); });
setInterval(refresh, 4500);
