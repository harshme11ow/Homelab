'use strict';

const byId = (id) => document.getElementById(id);
const number = new Intl.NumberFormat(undefined, { maximumFractionDigits: 1 });
const powerNumber = new Intl.NumberFormat(undefined, { maximumFractionDigits: 2 });
const clock = new Intl.DateTimeFormat(undefined, { hour: 'numeric', minute: '2-digit', second: '2-digit' });
const chart = byId('cpu-chart');
const context = chart.getContext('2d');
let history = [];
let chartSlots = 60;
let lastSample = null;
let refreshDelay = 5000;

function put(id, text) {
  const element = byId(id);
  if (element.textContent !== text) element.textContent = text;
}

function status(state, label) {
  byId('connection').dataset.state = state;
  put('connection-label', label);
}

function appLink(id, title, url) {
  const link = byId(id);
  const isLocal = url && ['127.0.0.1', 'localhost', '[::1]'].includes(new URL(url, location.href).hostname);
  if (url) {
    link.href = url;
    link.setAttribute('aria-label', `Open ${title}${isLocal ? ' on this computer' : ''}`);
    put(id, isLocal ? 'Open locally' : 'Open');
  } else {
    link.removeAttribute('href');
  }
  link.hidden = !url;
  byId(`${id}-state`).hidden = Boolean(url);
  put(`${id}-state`, 'Link not configured');
}

function size(bytes) {
  const gib = bytes / (1024 ** 3);
  return gib < 1 ? `${number.format(bytes / (1024 ** 2))} MiB` : `${number.format(gib)} GiB`;
}

function showUsage(id, usage, fallback) {
  const bar = byId(`${id}-bar`);
  bar.hidden = !usage;
  if (!usage) {
    put(id, '—');
    put(`${id}-detail`, fallback);
    return;
  }
  const percent = 100 * usage.used / usage.total;
  bar.value = percent;
  put(id, `${number.format(percent)}%`);
  put(`${id}-detail`, `${size(usage.used)} / ${size(usage.total)}${usage.path ? ` · ${usage.path}` : ''}`);
}

function duration(seconds) {
  if (!Number.isFinite(seconds)) return '—';
  const minutes = Math.floor(seconds / 60);
  if (!minutes) return `${Math.floor(seconds)}s`;
  const days = Math.floor(minutes / 1440);
  const hours = Math.floor(minutes / 60) % 24;
  return [days && `${days}d`, (days || hours) && `${hours}h`, `${minutes % 60}m`].filter(Boolean).join(' ');
}

function drawChart() {
  if (!context) return;
  const { width, height } = chart.getBoundingClientRect();
  const ratio = window.devicePixelRatio || 1;
  chart.width = Math.round(width * ratio);
  chart.height = Math.round(height * ratio);
  context.scale(ratio, ratio);
  if (!width || !height) return;

  context.strokeStyle = '#303d33';
  context.beginPath();
  for (const fraction of [0.12, 0.5, 0.88]) {
    context.moveTo(0, height * fraction);
    context.lineTo(width, height * fraction);
  }
  context.stroke();

  const points = history.map((percent, index) => {
    const x = 2 + (width - 4) * (chartSlots - history.length + index) / (chartSlots - 1);
    return Number.isFinite(percent) ? [x, 3 + (height - 6) * (1 - percent / 100)] : null;
  });
  context.strokeStyle = '#d4fb77';
  context.lineWidth = 1.75;
  context.lineJoin = 'round';
  context.lineCap = 'round';
  context.beginPath();
  let connected = false;
  for (const point of points) {
    if (!point) {
      connected = false;
    } else if (connected) {
      context.lineTo(...point);
    } else {
      context.moveTo(...point);
      connected = true;
    }
  }
  context.stroke();
  const latest = points.at(-1);
  if (latest) {
    context.beginPath();
    context.fillStyle = '#d4fb77';
    context.arc(...latest, 1.8, 0, 2 * Math.PI);
    context.fill();
  }
}

function showTelemetry(sample) {
  put('host', [sample.host, sample.model].filter(Boolean).join(' · '));
  if (sample.available) {
    const stamp = clock.format(sample.sampled_at * 1000);
    const stale = Date.now() - sample.sampled_at * 1000 > sample.interval * 3000;
    status(stale ? 'stale' : 'live', stale ? 'Telemetry delayed' : 'Telemetry live');
    put('updated', `Last sample ${stamp} · Every ${sample.interval}s`);
    lastSample = stamp;
  } else {
    status('offline', 'Telemetry unavailable');
    put('updated', 'Pi telemetry is unavailable on this host');
    lastSample = null;
  }

  put('cpu', Number.isFinite(sample.cpu_percent) ? `${number.format(sample.cpu_percent)}%` : '—');
  put('cpu-detail', sample.available ? `Last ${sample.history_seconds / 60} minutes` : 'CPU readings unavailable');
  history = sample.cpu_history;
  chartSlots = Math.max(2, sample.history_seconds / sample.interval);
  drawChart();
  showUsage('memory', sample.memory, 'RAM readings unavailable');
  showUsage('storage', sample.storage, 'Disk readings unavailable');
  put('power', sample.power ? `${powerNumber.format(sample.power.watts)} W` : '—');
  const source = sample.power?.source;
  const powerLabel = { meter: 'Meter reading', pi5_rails: 'Pi 5 power rail estimate' }[source];
  put('power-detail', powerLabel ?? 'Power reading unavailable');
  put('runtime-total', duration(sample.runtime?.total_seconds));
  put('runtime-peak', duration(sample.runtime?.peak_seconds));
  put('runtime-current', duration(sample.runtime?.current_seconds));
  put('temperature', Number.isFinite(sample.temperature_c) ? `${number.format(sample.temperature_c)} °C` : '—');
}

async function refresh() {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 4500);
  try {
    const response = await fetch('/api/telemetry', { signal: controller.signal, cache: 'no-store' });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const { apps, telemetry } = await response.json();
    appLink('job-scout', 'Job Scout', apps.job_scout);
    appLink('mission-control', 'Mission Control', apps.mission_control);
    refreshDelay = telemetry.interval * 1000;
    showTelemetry(telemetry);
  } catch {
    status(lastSample ? 'stale' : 'offline', lastSample ? 'Telemetry delayed' : 'Disconnected');
    put('updated', lastSample ? `Last sample ${lastSample} · Reconnecting` : 'Reconnecting to the dashboard');
    for (const id of ['job-scout-state', 'mission-control-state']) {
      if (byId(id).textContent === 'Loading link') put(id, 'Link unavailable');
    }
  } finally {
    clearTimeout(timeout);
    setTimeout(refresh, refreshDelay);
  }
}

new ResizeObserver(drawChart).observe(chart);
refresh();
