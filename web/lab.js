'use strict';

const get = (id) => document.getElementById(id);
const tool = get('main').dataset.tool;
get('tool-content').append(get(tool).content.cloneNode(true));
const status = get('tool-status');
const formatter = new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeStyle: 'short' });
const tickFormat = new Intl.DateTimeFormat(undefined, { hour: 'numeric', minute: '2-digit' });
const dayFormat = new Intl.DateTimeFormat(undefined, { month: 'short', day: 'numeric' });
const number = new Intl.NumberFormat(undefined, { maximumFractionDigits: 1 });
let graphData;
let busy = false;
let controller;
let inventory = [];
let inventoryPage = 0;
let manager = false;
let selectedSubject = '';

function elem(tag, text, className) {
  const node = document.createElement(tag);
  if (text != null) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function date(value) { return Number.isFinite(value) ? formatter.format(value * 1000) : '—'; }
function duration(value) {
  if (!Number.isFinite(value)) return '—';
  if (value < 60) return `${number.format(value)} s`;
  if (value < 3600) return `${Math.floor(value / 60)} min`;
  return `${Math.floor(value / 3600)} h ${Math.floor(value % 3600 / 60)} min`;
}

function bytes(value) {
  if (!Number.isFinite(value)) return '—';
  const unit = Math.min(3, Math.floor(Math.log(Math.max(value, 1)) / Math.log(1024)));
  return `${number.format(value / 1024 ** unit)} ${['B', 'KiB', 'MiB', 'GiB'][unit]}`;
}

function detail(id, values) {
  get(id).replaceChildren(...values.map(([label, value]) => {
    const cell = elem('div');
    cell.append(elem('dt', label), elem('dd', value ?? '—'));
    return cell;
  }));
}

function events(id, values) {
  get(id).replaceChildren(...(values.length ? values.map(([time, label]) => {
    const row = elem('li');
    row.append(elem('span', label), elem('time', date(time)));
    return row;
  }) : [elem('li', 'No events recorded.') ]));
}

async function request(path, options) {
  const response = await fetch(path, { cache: 'no-store', ...options });
  const data = await response.json();
  if (!response.ok) throw Error(data.error || `Request failed (${response.status})`);
  return data;
}

function operations(data) {
  const backup = data.backup;
  get('backup-message').textContent = backup.message || 'Waiting for the off-Pi backup worker.';
  detail('backup-readings', [
    ['Destination', backup.destination], ['Last successful backup', date(backup.last_success)],
    ['Last verified restore', date(backup.last_verified_restore)],
    ['Verified backup age', duration(backup.verified_age)], ['Next scheduled backup', date(backup.next_due)],
    ['Missed verification windows', backup.missed_slots?.length ?? '—'],
    ['Job Scout database', backup.includes_job_scout ? 'Included' : 'Awaiting database export'],
    ['Last attempted', date(backup.last_attempt)], ['Snapshot', backup.snapshot_id?.slice(0, 12)],
  ]);
  get('last-check').textContent = data.checked ? `Checked ${date(data.checked)}` : 'Waiting for the first check.';
  get('service-checks').replaceChildren(...data.checks.map((check) => {
    const row = elem('article');
    const state = elem('span', { ok: 'Healthy', fail: 'Check failed', waiting: 'Waiting', paused: 'Paused' }[check.state], 'lab-state');
    state.dataset.state = check.state;
    row.append(elem('h3', check.name), state, elem('p', check.detail), elem('p', `Last data ${date(check.source_at)}`));
    return row;
  }));
  inventory = data.inventory ?? [];
  manager = data.management === true;
  get('admin-key-panel').hidden = !manager;
  get('inventory-status').textContent = `Pi checked ${date(data.inventory_checked)} · Windows reported ${date(data.windows_reported)}`;
  renderInventory();
}

const inventoryLabels = ['State', 'Last run', 'Next run', 'Duration', 'CPU', 'Memory', 'Restarts', 'Failures', 'Missed', 'Action'];
const perInventoryPage = 20;
const labUnit = /(?:home.?lab|job-scout|syncthing|pihole|tailscale|ssh|VS Code Server)/i;
function renderInventory() {
  const scope = get('inventory-scope').value;
  const query = get('inventory-search').value.trim().toLowerCase();
  const rows = inventory.filter(row => (scope === 'all' || row.scope === scope ||
    (scope === 'lab' && labUnit.test(row.name))) && row.name.toLowerCase().includes(query));
  const pages = Math.max(1, Math.ceil(rows.length / perInventoryPage));
  inventoryPage = Math.min(inventoryPage, pages - 1);
  get('inventory-pages').textContent = `Page ${inventoryPage + 1} of ${pages} · ${rows.length} entries`;
  get('inventory-prev').disabled = inventoryPage === 0;
  get('inventory-next').disabled = inventoryPage >= pages - 1;
  const current = rows.slice(inventoryPage * perInventoryPage, (inventoryPage + 1) * perInventoryPage);
  get('inventory-rows').replaceChildren(...current.map(row => {
    const tr = elem('tr');
    const heading = elem('th');
    heading.scope = 'row';
    heading.append(elem('strong', row.name), elem('small', [row.scope, row.kind, row.target].filter(Boolean).join(' · ')));
    tr.append(heading);
    const memory = !Number.isFinite(row.memory) ? '—' : [bytes(row.memory), row.memory_method].filter(Boolean).join(' ');
    const cpu = Number.isFinite(row.cpu) ? `${number.format(row.cpu)}%` : '—';
    const result = row.result && row.result !== 'success' ? row.result : null;
    const code = row.code && ![267009, 267011].includes(row.code) ? `exit ${row.code}` : null;
    const values = [[row.stale ? 'stale' : row.state, row.stale ? row.state : row.detail, result, code].filter(Boolean).join(' · '),
      date(row.last), date(row.next), duration(row.duration),
      row.cpu_peak == null ? cpu : `${cpu} · peak ${number.format(row.cpu_peak)}%`,
      row.memory_peak == null ? memory : `${memory} · peak ${bytes(row.memory_peak)}`,
      row.restarts == null && !row.observed_restarts ? null : `${row.restarts ?? 0} auto · ${row.observed_restarts ?? 0} observed`,
      row.failures, row.missed ?? (row.kind === 'timer' || row.scope === 'cron' ? row.observed_misses : null)];
    for (const [index, value] of values.entries()) {
      const cell = elem('td', value ?? '—');
      cell.dataset.label = inventoryLabels[index];
      if (index === 7 && row.failures) {
        const link = elem('a', String(row.failures), 'text-link');
        link.href = '#activity';
        link.addEventListener('click', () => {
          selectedSubject = row.failure_subject || row.id;
          get('event-source').value = '';
          get('event-severity').value = '';
          refreshTimeline();
        });
        cell.replaceChildren(link);
      }
      tr.append(cell);
    }
    const actions = elem('td', manager && row.manageable ? null : '—');
    actions.dataset.label = 'Action';
    if (manager && row.manageable) {
      const restart = elem('button', 'Restart', 'lab-button');
      restart.type = 'button';
      restart.addEventListener('click', () => {
        if (window.confirm(`Restart ${row.name}?`)) manage('restart', row.id);
      });
      actions.append(restart);
    }
    tr.append(actions);
    return tr;
  }));
}

async function manage(action, key) {
  const password = get('admin-key');
  if (!password.value) {
    status.textContent = 'Enter the HomeLab admin key above.';
    password.focus();
    return;
  }
  try {
    const result = await request(`/api/lab/manage/${action}/${encodeURIComponent(key)}`, {
      method: 'POST', headers: { 'X-HomeLab-Action': 'operations', 'X-HomeLab-Admin': password.value },
    });
    status.textContent = result.message;
    await Promise.allSettled([refreshAlerts(), refreshTimeline()]);
  } catch (error) {
    status.textContent = error.message;
  }
}

async function refreshAlerts(signal) {
  const alerts = await request('/api/lab/notifications', { signal });
  const alertList = get('notification-rows');
  const count = alerts.filter(row => row.active && !row.acknowledged).length;
  get('notifications-status').textContent = count ? `${count} unacknowledged` : 'No unacknowledged alerts';
  alertList.replaceChildren(...(alerts.length ? alerts.map(row => {
    const item = elem('li');
    const summary = elem('div');
    summary.append(elem('span', row.severity, `ops-severity ${row.severity}`), elem('strong', row.message),
      elem('small', `${row.active ? (row.acknowledged ? 'Acknowledged' : 'Active') : 'Resolved'} · ${date(row.changed)}`));
    item.append(summary);
    if (manager && row.active && !row.acknowledged) {
      const acknowledge = elem('button', 'Acknowledge', 'lab-button');
      acknowledge.type = 'button';
      acknowledge.addEventListener('click', () => manage('ack', row.id));
      item.append(acknowledge);
    }
    return item;
  }) : [elem('li', 'No alerts recorded.')]));
}

async function refreshTimeline(signal) {
  const source = get('event-source').value;
  const severity = get('event-severity').value;
  const subject = selectedSubject;
  get('clear-subject').hidden = !subject;
  try {
    const rows = await request(`/api/lab/timeline?${new URLSearchParams({ source, severity, subject })}`, { signal });
    if (source !== get('event-source').value || severity !== get('event-severity').value || subject !== selectedSubject) return;
    get('activity-rows').replaceChildren(...(rows.length ? rows.map(row => {
      const item = elem('li');
      const summary = elem('div');
      summary.append(elem('span', row.severity, `ops-severity ${row.severity}`), elem('strong', row.message),
        elem('small', row.source));
      item.append(summary, elem('time', date(row.at)));
      return item;
    }) : [elem('li', 'No matching activity.')]));
  } catch (error) {
    if (error.name !== 'AbortError') get('activity-rows').replaceChildren(elem('li', 'Could not refresh activity.'));
  }
}

const graphLabels = ['CPU temperature (°C)', 'CPU usage (%)', 'Load average (1m)', 'RAM used (%)', 'Storage used (%)'];

function history(data) {
  graphData = data;
  const grid = get('history-graphs');
  if (!grid.children.length) {
    grid.replaceChildren(...graphLabels.map(title => {
      const card = elem('article', null, 'metric');
      const caption = elem('p', '', 'metric-detail');
      const plot = elem('canvas');
      plot.setAttribute('aria-hidden', 'true');
      card.append(elem('h3', title), caption, plot);
      return card;
    }));
  }
  drawHistory();
  get('history-count').textContent = `${data.points.length} recorded points · ${data.step / 60} min intervals`;
  events('history-events', data.events.map(([time, kind, message]) => [time, `${kind} · ${message}`]));
}

function drawHistory() {
  if (!graphData) return;
  const { start, end, points, step, events: timeline } = graphData;
  [...get('history-graphs').children].forEach((card, index) => {
    const canvas = card.lastElementChild;
    const ctx = canvas.getContext('2d');
    const width = canvas.clientWidth;
    const height = canvas.clientHeight;
    if (!ctx || width < 100) return;
    const ratio = Math.min(devicePixelRatio, 2);
    canvas.width = width * ratio;
    canvas.height = height * ratio;
    ctx.scale(ratio, ratio);
    const data = points.map(row => [row[0], row[index + 1]]).filter(row => Number.isFinite(row[1]));
    const values = data.map(row => row[1]);
    card.children[1].textContent = values.length ? `Latest ${number.format(values.at(-1))} · min ${number.format(Math.min(...values))} · max ${number.format(Math.max(...values))}` : 'Waiting for samples';
    const min = values.length ? Math.floor(Math.min(...values) / 5) * 5 : 0;
    const max = values.length ? Math.max(min + (index === 2 ? 1 : 5), Math.ceil(Math.max(...values) / 5) * 5) : 10;
    const left = 43, right = width - 10, top = 10, bottom = height - 25;
    const x = t => left + (right - left) * (t - start) / Math.max(end - start, 1);
    const y = value => bottom - (bottom - top) * (value - min) / (max - min);
    ctx.font = '11px monospace';
    ctx.fillStyle = '#9bb3bf';
    for (const value of [min, (min + max) / 2, max]) {
      ctx.strokeStyle = '#294553';
      ctx.beginPath(); ctx.moveTo(left, y(value)); ctx.lineTo(right, y(value)); ctx.stroke();
      ctx.fillText(number.format(value), 2, y(value) + 4);
    }
    const timeFormat = end - start === 86400 ? tickFormat : dayFormat;
    ctx.fillText(timeFormat.format(start * 1000), left, height - 6);
    const endLabel = timeFormat.format(end * 1000);
    ctx.fillText(endLabel, right - ctx.measureText(endLabel).width, height - 6);
    for (const [time, kind] of timeline) {
      if (kind === 'Service' || time < start || time > end) continue;
      ctx.strokeStyle = '#c5a06a';
      ctx.beginPath(); ctx.moveTo(x(time), top); ctx.lineTo(x(time), bottom); ctx.stroke();
    }
    ctx.strokeStyle = index === 0 ? '#9cdecb' : '#86c9db';
    ctx.fillStyle = ctx.strokeStyle;
    ctx.lineWidth = 1.5;
    ctx.beginPath();
    let previous = -Infinity;
    for (const [time, value] of data) {
      if (time - previous > step) ctx.moveTo(x(time), y(value));
      else ctx.lineTo(x(time), y(value));
      previous = time;
    }
    ctx.stroke();
    if (data.length) {
      const [time, value] = data.at(-1);
      ctx.beginPath(); ctx.arc(x(time), y(value), 2, 0, Math.PI * 2); ctx.fill();
    }
  });
}

function files(data) {
  get('file-quota').textContent = `${bytes(data.used)} of ${bytes(data.limit)} used · ${bytes(data.file_limit)} per file`;
  get('drop-files').replaceChildren(...(data.files.length ? data.files.map(file => {
    const row = elem('li');
    const text = elem('div', null, 'drop-name');
    text.append(elem('strong', file.name), elem('p', `${bytes(file.size)} · ${date(file.added)}`));
    const actions = elem('div', null, 'drop-actions');
    const download = elem('a', 'Download', 'text-link');
    download.href = `/file-drop/file/${file.id}`;
    download.download = file.name;
    const remove = elem('button', 'Remove', 'lab-button');
    remove.type = 'button';
    remove.addEventListener('click', () => {
      if (window.confirm(`Remove ${file.name} from HomeLab?`)) changeFiles(() => request(`/api/lab/files/${file.id}`, {
        method: 'DELETE', headers: { 'X-HomeLab-Action': 'file-drop' },
      }), 'File removed.');
    });
    actions.append(download, remove);
    row.append(text, actions);
    return row;
  }) : [elem('li', 'No files have been uploaded.') ]));
}

function projects(data) {
  get('sync-message').textContent = data.available ? 'The Pi syncs the dedicated Shared Projects folder with paired devices.' : 'Syncthing has not reported a shared folder yet.';
  detail('sync-readings', [['State', data.state], ['Files on the Pi', data.files], ['Stored data', bytes(data.bytes)],
    ['Files pending', data.pending], ['Connected devices', data.peers]]);
}

function dns(data) {
  const current = data.available === true;
  get('dns-message').textContent = current ? 'Set this resolver on the individual devices you want to filter.' : 'Pi-hole is awaiting installation on the Pi.';
  detail('dns-readings', [['Resolver', current ? data.address : null], ['Status', current ? 'Available' : 'Setup pending']]);
  if (current && /^https:\/\//.test(data.admin_url || '')) {
    get('dns-admin').href = data.admin_url;
    get('dns-admin').hidden = false;
  }
}

async function load() {
  controller?.abort();
  const current = new AbortController();
  controller = current;
  try {
    const query = tool === 'history' ? `?days=${get('history-range').value}` : '';
    const data = await request(`/api/lab/${tool}${query}`, { signal: current.signal });
    ({ operations, history, files, projects, dns })[tool](data);
    if (tool === 'operations') await Promise.all([refreshAlerts(current.signal), refreshTimeline(current.signal)]);
  } catch (error) {
    if (error.name !== 'AbortError') status.textContent = 'Could not refresh this page.';
  }
}

async function changeFiles(action, completion) {
  if (busy) return;
  busy = true;
  const form = get('file-upload');
  const button = form.querySelector('button');
  button.disabled = true;
  status.textContent = 'Working…';
  try {
    await action();
    await load();
    status.textContent = completion;
  } catch (error) {
    status.textContent = error.message;
  } finally {
    busy = false;
    button.disabled = false;
  }
}

if (tool === 'files') {
  get('file-upload').addEventListener('submit', (event) => {
    event.preventDefault();
    const input = get('upload-input');
    const file = input.files[0];
    if (!file) return;
    changeFiles(async () => {
      await request('/api/lab/files', { method: 'POST', body: file, headers: {
        'X-HomeLab-Action': 'file-drop', 'X-HomeLab-Filename': encodeURIComponent(file.name),
      } });
      input.value = '';
    }, 'File uploaded.');
  });
}
if (tool === 'history') {
  get('history-range').addEventListener('change', load);
  window.addEventListener('resize', drawHistory);
}
if (tool === 'operations') {
  for (const id of ['inventory-scope', 'inventory-search']) {
    get(id).addEventListener(id === 'inventory-search' ? 'input' : 'change', () => {
      inventoryPage = 0;
      renderInventory();
    });
  }
  get('inventory-prev').addEventListener('click', () => { inventoryPage--; renderInventory(); });
  get('inventory-next').addEventListener('click', () => { inventoryPage++; renderInventory(); });
  for (const id of ['event-source', 'event-severity']) {
    get(id).addEventListener('change', () => refreshTimeline());
  }
  get('clear-subject').addEventListener('click', () => { selectedSubject = ''; refreshTimeline(); });
}
load();
setInterval(() => { if (!busy && !document.hidden) load(); }, tool === 'operations' ? 45000 : 15000);
