'use strict';

const byId = (id) => document.getElementById(id);
const number = new Intl.NumberFormat(undefined, { maximumFractionDigits: 1 });
const clock = new Intl.DateTimeFormat(undefined, { hour: 'numeric', minute: '2-digit', second: '2-digit' });
const calendar = new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeStyle: 'short' });
const missing = '—';
const theme = getComputedStyle(document.documentElement);
const chartGrid = theme.getPropertyValue('--line').trim();
const cpuChart = makeChart('cpu-chart', '--cyan');
const temperatureChart = makeChart('temperature-chart', '--mint');
const diskView = makeRateView('disk', 'mmcblk0');
const networkView = makeRateView('network', 'tailscale0');
const charts = [cpuChart, temperatureChart, diskView.chart, networkView.chart];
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

function makeChart(id, ...colors) {
  const canvas = byId(id);
  return {
    canvas, context: canvas.getContext('2d'), minimum: 0, maximum: 100,
    traces: colors.map((color) => ({ color: theme.getPropertyValue(color).trim(), values: [] })),
  };
}

function numeric(value, suffix = '') {
  return Number.isFinite(value) ? number.format(value) + suffix : missing;
}

function bytes(value) {
  if (!Number.isFinite(value) || value < 0) return missing;
  const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB', 'PiB'];
  const unit = Math.min(units.length - 1, Math.floor(Math.log(Math.max(value, 1)) / Math.log(1024)));
  return numeric(value / 1024 ** unit, ' ' + units[unit]);
}

function rate(value) {
  return Number.isFinite(value) ? bytes(value) + '/s' : missing;
}

function pair(a, b, format = numeric) {
  return format(a) + ' / ' + format(b);
}

function showUsage(id, usage, fallback) {
  const bar = byId(`${id}-bar`);
  bar.hidden = !usage;
  if (!usage) {
    put(id, missing);
    put(`${id}-detail`, fallback);
    return;
  }
  const percent = 100 * usage.used / usage.total;
  bar.value = percent;
  put(id, numeric(percent, '%'));
  put(`${id}-detail`, pair(usage.used, usage.total, bytes) + (usage.path ? ` · ${usage.path}` : ''));
}

function duration(seconds) {
  if (!Number.isFinite(seconds)) return missing;
  const minutes = Math.floor(seconds / 60);
  if (!minutes) return `${Math.floor(seconds)}s`;
  const days = Math.floor(minutes / 1440);
  const hours = Math.floor(minutes / 60) % 24;
  return [days && `${days}d`, (days || hours) && `${hours}h`, `${minutes % 60}m`].filter(Boolean).join(' ');
}

function drawTrace(context, width, height, minimum, maximum, trace) {
  const { values, color } = trace;
  const points = values.map((value, index) => {
    if (!Number.isFinite(value)) return null;
    const x = 2 + (width - 4) * (chartSlots - values.length + index) / (chartSlots - 1);
    const fraction = (value - minimum) / (maximum - minimum);
    return [x, 3 + (height - 6) * (1 - fraction)];
  });
  context.strokeStyle = color;
  context.lineWidth = 1.75;
  context.lineJoin = 'round';
  context.lineCap = 'round';
  context.beginPath();
  let connected = false;
  let latest;
  for (const point of points) {
    if (!point) {
      connected = false;
      continue;
    }
    if (connected) context.lineTo(...point);
    else context.moveTo(...point);
    connected = true;
    latest = point;
  }
  context.stroke();
  if (latest) {
    context.beginPath();
    context.fillStyle = color;
    context.arc(...latest, 1.8, 0, 2 * Math.PI);
    context.fill();
  }
}

function drawChart({ canvas, context, traces, minimum, maximum }) {
  if (!context) return;
  const { width, height } = canvas.getBoundingClientRect();
  if (width <= 4 || height <= 6) return;
  const ratio = window.devicePixelRatio || 1;
  canvas.width = Math.round(width * ratio);
  canvas.height = Math.round(height * ratio);
  context.scale(ratio, ratio);
  context.strokeStyle = chartGrid;
  context.beginPath();
  for (const y of [3, height / 2, height - 3]) {
    context.moveTo(0, y);
    context.lineTo(width, y);
  }
  context.stroke();
  for (const trace of traces) drawTrace(context, width, height, minimum, maximum, trace);
}

function showTemperature(sample, period) {
  const series = sample.temperature_history ?? [sample.temperature_c];
  temperatureChart.traces[0].values = series;
  const readings = series.filter(Number.isFinite);
  put('temperature', numeric(sample.temperature_c, ' °C'));
  put('temperature-detail', readings.length ? period : 'Temperature readings unavailable');
  byId('temperature-scale').hidden = !readings.length;
  if (readings.length) {
    temperatureChart.minimum = 2 * Math.floor((Math.min(...readings) - 0.75) / 2);
    temperatureChart.maximum = 2 * Math.ceil((Math.max(...readings) + 0.75) / 2);
    put('temperature-low', numeric(temperatureChart.minimum, '°'));
    put('temperature-high', numeric(temperatureChart.maximum, '°'));
  }
}

function makeRateView(id, preferred) {
  const selector = byId(`${id}-device`);
  const view = { id, preferred, selector, chart: makeChart(`${id}-chart`, '--cyan', '--mint'), devices: [], period: '' };
  selector.addEventListener('change', () => drawThroughput(view));
  return view;
}

function configureThroughput(view, devices, period) {
  const { selector, preferred } = view;
  const options = devices.map(({ name }) => name);
  const signature = JSON.stringify(options);
  if (selector.dataset.devices !== signature) {
    const old = selector.value;
    selector.replaceChildren(...options.map((name) => new Option(name, name)));
    if (!options.length) selector.add(new Option('Unavailable', ''));
    selector.value = options.includes(old) ? old : options.includes(preferred) ? preferred : options[0] ?? '';
    selector.disabled = !options.length;
    selector.dataset.devices = signature;
  }
  view.devices = devices;
  view.period = period;
}

function drawThroughput({ id, chart, selector, devices, period }) {
  const selected = devices.find(({ name }) => selector.value === name);
  const history = selected?.history ?? [];
  chart.traces.forEach((trace, index) => { trace.values = history.map((values) => values[index]); });
  const readings = history.flat().filter(Number.isFinite);
  const peak = Math.max(1, ...readings);
  const step = 10 ** Math.floor(Math.log10(peak));
  chart.maximum = Math.ceil(peak / step) * step;
  put(`${id}-detail`, readings.length ? period : selected ? 'Waiting for rate samples' : 'Throughput unavailable');
  put(`${id}-high`, rate(chart.maximum));
  byId(`${id}-scale`).hidden = !readings.length;
  drawChart(chart);
}

function readings(id, rows) {
  const grid = byId(id);
  if (grid.children.length !== rows.length) {
    grid.replaceChildren(...rows.map(([label]) => {
      const cell = document.createElement('div');
      const name = document.createElement('dt');
      name.textContent = label;
      cell.append(name, document.createElement('dd'));
      return cell;
    }));
  }
  rows.forEach(([, value, warning], index) => {
    const cell = grid.children[index].lastElementChild;
    const text = value || missing;
    if (cell.textContent !== text) cell.textContent = text;
    cell.toggleAttribute('data-warning', Boolean(warning));
  });
}

function table(id, rows, empty) {
  const body = byId(id);
  const signature = JSON.stringify(rows);
  if (body.dataset.rows === signature) return;
  body.dataset.rows = signature;
  if (!rows.length) {
    const row = body.ownerDocument.createElement('tr');
    const cell = row.insertCell();
    cell.colSpan = body.previousElementSibling.rows[0].cells.length;
    cell.className = 'missing';
    cell.textContent = empty;
    body.replaceChildren(row);
    return;
  }
  body.replaceChildren(...rows.map((values) => {
    const row = document.createElement('tr');
    const heading = document.createElement('th');
    heading.scope = 'row';
    heading.textContent = values[0] || missing;
    row.append(heading);
    for (const value of values.slice(1)) row.insertCell().textContent = value || missing;
    return row;
  }));
}

function showCompute(cpu) {
  const flags = cpu.throttling;
  readings('compute-details', [
    ['Logical cores', numeric(cpu.cores)],
    ['Load average (1 / 5 / 15m)', cpu.load?.map((value) => numeric(value)).join(' / ')],
    ['Current firmware flags', flags ? flags.current.join(', ') || 'Clear' : missing, flags?.current.length],
    ['Firmware flags since boot', flags ? flags.since_boot.join(', ') || 'Clear' : missing],
  ]);
  table('cpu-policies', (cpu.policies ?? []).map((policy) => [
    policy.policy, policy.cpus, policy.governor, numeric(policy.mhz, ' MHz'),
    numeric(policy.min_mhz, ' MHz'), numeric(policy.max_mhz, ' MHz'),
  ]), 'CPU frequency information unavailable.');
  table('sensors', (cpu.sensors ?? []).map((sensor) => [
    sensor.device, sensor.label, numeric(sensor.value, ' ' + sensor.unit),
  ]), 'Temperature and fan sensors unavailable.');
}

function showMemory(memory, ram) {
  showUsage('memory-use', ram, 'RAM readings unavailable');
  const swap = memory.SwapTotal > 0 && Number.isFinite(memory.SwapFree)
    ? { used: Math.max(0, memory.SwapTotal - memory.SwapFree), total: memory.SwapTotal } : null;
  showUsage('swap-use', swap, memory.SwapTotal === 0 ? 'Swap is disabled' : 'Swap readings unavailable');
  readings('memory-details', [
    ['Available RAM', bytes(memory.MemAvailable)],
    ['Free RAM', bytes(memory.MemFree)],
    ['Page cache', bytes(memory.Cached)],
    ['Buffers', bytes(memory.Buffers)],
    ['Shared memory', bytes(memory.Shmem)],
    ['Reclaimable kernel memory', bytes(memory.SReclaimable)],
    ['Dirty pages', bytes(memory.Dirty)],
    ['Free swap', bytes(memory.SwapFree)],
    ['Page faults', numeric(memory.pgfault)],
    ['Major page faults', numeric(memory.pgmajfault)],
    ['Swap pages in / out', pair(memory.pswpin, memory.pswpout)],
    ['Out-of-memory kills', numeric(memory.oom_kill)],
  ]);
}

function showStorage(filesystems, disks, storage, period) {
  showUsage('storage-use', storage, 'Disk readings unavailable');
  configureThroughput(diskView, disks, period);
  drawThroughput(diskView);
  table('filesystems', filesystems.map((fs) => [
    fs.mount, fs.type + (fs.readonly ? ' · read-only' : ''), fs.device, pair(fs.used, fs.total, bytes),
    bytes(fs.available), pair(fs.inodes_free, fs.inodes),
  ]), 'Mounted filesystem details unavailable.');
  table('disks', disks.map((disk) => [
    disk.name, bytes(disk.capacity), pair(disk.rate_in, disk.rate_out, rate), pair(disk.bytes_in, disk.bytes_out, bytes),
    pair(disk.reads, disk.writes), numeric(disk.in_flight), numeric(disk.busy_percent, '%'),
  ]), 'Block device counters unavailable.');
}

function showNetwork(interfaces, period) {
  configureThroughput(networkView, interfaces, period);
  drawThroughput(networkView);
  table('interfaces', interfaces.map((link) => [
    link.name, link.state, numeric(link.speed_mbps, ' Mbps') + ' / ' + numeric(link.mtu),
    pair(link.rate_in, link.rate_out, rate), pair(link.bytes_in, link.bytes_out, bytes),
    pair(link.packets_in, link.packets_out), pair(link.errors_in, link.errors_out), pair(link.drops_in, link.drops_out),
  ]), 'Network counters unavailable.');
}

function showSystem(system, runtime) {
  put('runtime-total', duration(runtime?.total_seconds));
  put('runtime-peak', duration(runtime?.peak_seconds));
  put('runtime-current', duration(runtime?.current_seconds));
  readings('system-details', [
    ['Operating system', system.os],
    ['Kernel', system.kernel],
    ['Architecture', system.architecture],
    ['Last boot', Number.isFinite(system.boot_time) ? calendar.format(system.boot_time * 1000) : missing],
    ['Total tasks', numeric(system.tasks)],
    ['Runnable tasks', numeric(system.running)],
    ['Blocked tasks', numeric(system.blocked)],
    ['Processes forked', numeric(system.forks)],
    ['Context switches', numeric(system.context_switches)],
    ['Interrupts', numeric(system.interrupts)],
    ['Allocated file handles', numeric(system.allocated_handles)],
    ['File handle limit', system.max_handles >= Number.MAX_SAFE_INTEGER ? 'Unlimited' : numeric(system.max_handles)],
    ['Random pool entropy', numeric(system.entropy_bits, ' bits')],
  ]);
  table('services', (system.services ?? []).map((service) => [
    service.name, [service.state, service.substate].filter(Boolean).join(' · '), numeric(service.tasks), bytes(service.memory),
  ]), 'Systemd service status unavailable.');
  table('pressure', (system.pressure ?? []).map((entry) => [
    entry.resource.toUpperCase(), entry.kind === 'full' ? 'All' : 'Some',
    numeric(entry.avg10, '%'), numeric(entry.avg60, '%'), numeric(entry.avg300, '%'),
  ]), 'The kernel is not reporting pressure stall data.');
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

  const period = `Last ${sample.history_seconds / 60} minutes`;
  put('cpu', numeric(sample.cpu_percent, '%'));
  put('cpu-detail', sample.available ? period : 'CPU readings unavailable');
  cpuChart.traces[0].values = sample.cpu_history;
  chartSlots = Math.max(2, sample.history_seconds / sample.interval);
  showTemperature(sample, period);
  drawChart(cpuChart);
  drawChart(temperatureChart);

  const details = sample.details ?? {};
  showCompute(details.cpu ?? {});
  showMemory(details.memory ?? {}, sample.memory);
  showStorage(details.filesystems ?? [], details.disks ?? [], sample.storage, period);
  showNetwork(details.network ?? [], period);
  showSystem(details.system ?? {}, sample.runtime);
}

async function refresh() {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 4500);
  try {
    const response = await fetch('/api/telemetry', { signal: controller.signal, cache: 'no-store' });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const { telemetry } = await response.json();
    refreshDelay = telemetry.interval * 1000;
    showTelemetry(telemetry);
  } catch {
    status(lastSample ? 'stale' : 'offline', lastSample ? 'Telemetry delayed' : 'Disconnected');
    put('updated', lastSample ? `Last sample ${lastSample} · Reconnecting` : 'Reconnecting to the dashboard');
  } finally {
    clearTimeout(timeout);
    setTimeout(refresh, refreshDelay);
  }
}

const chartObserver = new ResizeObserver(() => charts.forEach(drawChart));
charts.forEach(({ canvas }) => chartObserver.observe(canvas));
refresh();
