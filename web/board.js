const brush = (color, glyphs) => ({ color, glyphs });

const ink = {
  pcb: brush('#508893', '. . :. '),
  pcbEdge: brush('#87c6af', '===-'),
  pcbSide: brush('#477b7d', '::--'),
  trace: brush('#6cadad', '.:..'),
  silk: brush('#a4d5c4', '.+-'),
  solder: brush('#a4cfcc', ':+='),
  plastic: brush('#537d96', '::.:'),
  chip: brush('#5c91ac', ' .:..'),
  chipEdge: brush('#a5d6da', '=-+='),
  cap: brush('#7baec4', '++=++='),
  metal: brush('#668faa', ':=-+-:'),
  bright: brush('#d5edf5', '#*+=#'),
  cavities: brush('#31526a', '   .'),
  contact: brush('#bddbac', '::++'),
  pin: brush('#bfe0e4', '|I|'),
};

const surfaceStep = 0.052;
const frameInterval = 1000 / 15;

// The model uses the 3B's visible mechanical layout, with illustrative PCB traces.
function buildModel() {
  const points = [];

  function dot(x, y, z, paint, priority = 0) {
    const seed = (Math.floor(x * 19) * 73856093 ^ Math.floor(y * 19) * 19349663 ^ Math.floor(z * 16) * 83492791) >>> 0;
    const glyph = paint.glyphs[seed % paint.glyphs.length];
    points.push({ x, y, z, color: paint.color, glyph, priority });
  }

  function surface(origin, along, across, paint) {
    const columns = Math.ceil(Math.hypot(...along) / surfaceStep) || 1;
    const rows = Math.ceil(Math.hypot(...across) / surfaceStep) || 1;
    const select = typeof paint === 'function' ? paint : () => paint;
    for (let row = 0; row <= rows; row++) {
      for (let column = 0; column <= columns; column++) {
        const u = column / columns;
        const v = row / rows;
        const style = select(u, v);
        if (style) {
          dot(
            origin[0] + along[0] * u + across[0] * v,
            origin[1] + along[1] * u + across[1] * v,
            origin[2] + along[2] * u + across[2] * v,
            style,
          );
        }
      }
    }
  }

  function line(from, to, paint, priority = 0.065) {
    const dx = to[0] - from[0];
    const dy = to[1] - from[1];
    const dz = to[2] - from[2];
    const count = Math.max(1, Math.ceil(Math.hypot(dx, dy, dz) / 0.043));
    for (let step = 0; step <= count; step++) {
      const t = step / count;
      dot(from[0] + dx * t, from[1] + dy * t, from[2] + dz * t, paint, priority);
    }
  }

  function outline(corners, paint, priority = 0.15) {
    for (let i = 0; i < corners.length; i++) {
      line(corners[i], corners[(i + 1) % corners.length], paint, priority);
    }
  }

  // The camera stays above the board and faces the connectors, so these three
  // surfaces are the only sides a rectangular component can expose.
  function box(x, y, z, width, depth, height, { top, front = top, right = front, edge }) {
    const x1 = x + width;
    const y1 = y + depth;
    const z1 = z + height;
    surface([x, y, z1], [width, 0, 0], [0, depth, 0], top);
    surface([x, y1, z], [width, 0, 0], [0, 0, height], front);
    surface([x1, y, z], [0, depth, 0], [0, 0, height], right);
    if (edge) {
      outline([[x, y, z1], [x1, y, z1], [x1, y1, z1], [x, y1, z1]], edge);
      line([x1, y1, z1], [x1, y1, z], edge, 0.12);
      line([x1, y1, z], [x1, y, z], edge);
      line([x1, y1, z], [x, y1, z], edge);
    }
  }

  const holes = [[-3.9, -2.45], [-3.9, 2.45], [1.9, -2.45], [1.9, 2.45]];
  const boardTop = 0.16;
  surface([-4.25, -2.8, boardTop], [8.5, 0, 0], [0, 5.6, 0], (u, v) => {
    const x = u * 8.5 - 4.25;
    const y = v * 5.6 - 2.8;
    const roundedCorner = Math.max(0, Math.abs(x) - 3.95) + Math.max(0, Math.abs(y) - 2.5) > 0.3;
    return roundedCorner || holes.some(([hx, hy]) => (x - hx) ** 2 + (y - hy) ** 2 < 0.19 ** 2) ? null : ink.pcb;
  });
  const rim = [
    [-3.95, -2.8], [3.95, -2.8], [4.25, -2.5], [4.25, 2.5],
    [3.95, 2.8], [-3.95, 2.8], [-4.25, 2.5], [-4.25, -2.5],
  ];
  for (let i = 2; i <= 5; i++) {
    const [x, y] = rim[i];
    const [nextX, nextY] = rim[i + 1];
    surface([x, y, 0], [nextX - x, nextY - y, 0], [0, 0, boardTop], ink.pcbSide);
    line([x, y, 0], [nextX, nextY, 0], ink.pcbEdge);
  }
  outline(rim.map(([x, y]) => [x, y, boardTop]), ink.pcbEdge, 0.16);
  for (const [x, y] of holes) {
    for (let segment = 0; segment < 30; segment++) {
      const angle = segment * 2 * Math.PI / 30;
      dot(x + 0.215 * Math.cos(angle), y + 0.215 * Math.sin(angle), boardTop + 0.008, ink.solder, 0.06);
    }
  }

  // Bundled routes fan out from the main package. Staggered elbows leave
  // space for the surface-mount parts between traces.
  for (let i = 0; i < 9; i++) {
    const offset = i * 0.105;
    const z = boardTop + 0.01;
    const left = [-1.53, -0.37 + offset, z];
    const elbow = [-1.93 - offset * 0.43, -0.37 + offset, z];
    const pad = [-2.49 - offset * 0.43, 0.19 + offset, z];
    line(left, elbow, ink.trace);
    line(elbow, pad, ink.trace);
    dot(...pad, ink.solder, 0.055);

    const right = [0.04, -0.48 + offset, z];
    const step = [0.56 + offset * 0.58, -0.48 + offset, z];
    const bus = [1.21 + offset * 0.58, -1.13 + offset, z];
    line(right, step, ink.trace);
    line(step, bus, ink.trace);
    line(bus, [2.74, bus[1], z], ink.trace);
    dot(...bus, ink.solder, 0.056);

    const top = [-1.42 + offset, -0.72, z];
    const join = [-1.42 + offset, -1.47 + offset * 0.35, z];
    line(top, join, ink.trace);
    line(join, [-1.76 + offset, -2.01, z], ink.trace);
  }

  // The GPIO header is two separate rows of twenty pins.
  box(-3.67, -2.71, boardTop, 5.12, 0.56, 0.17, { top: ink.plastic, edge: ink.chipEdge });
  for (let pin = 0; pin < 20; pin++) {
    for (const row of [-2.62, -2.35]) {
      const x = -3.56 + pin * 0.254;
      box(x, row, 0.33, 0.075, 0.075, 0.32, { top: ink.bright, front: ink.pin, right: ink.contact });
      line([x + 0.04, row + 0.04, 0.35], [x + 0.04, row + 0.04, 0.65], ink.pin, 0.12);
      dot(x + 0.04, row + 0.04, 0.656, ink.bright, 0.15);
    }
  }

  box(-1.55, -0.79, boardTop, 1.63, 1.58, 0.24, { top: ink.chip, front: ink.plastic, edge: ink.chipEdge });
  box(1.16, -1.37, boardTop, 0.83, 0.88, 0.19, { top: ink.chip, front: ink.plastic, edge: ink.chipEdge });
  box(-3, -0.64, boardTop, 0.57, 0.63, 0.15, { top: ink.chip, front: ink.plastic, edge: ink.chipEdge });
  box(-3.37, 0.95, boardTop, 0.74, 0.6, 0.18, { top: ink.chip, front: ink.plastic, edge: ink.chipEdge });
  box(-3.81, -0.12, boardTop, 0.13, 0.69, 0.045, { top: ink.silk, front: ink.pcbSide });
  dot(-1.4, -0.64, 0.409, ink.silk, 0.056);

  const packageMark = ['##. .## #.#', '#.# #.. ###', '##. #.. #.#', '#.# #.. #.#', '##. .## #.#'];
  packageMark.forEach((row, y) => {
    [...row].forEach((pixel, x) => {
      if (pixel === '#') dot(-1.25 + x * 0.086, -0.19 + y * 0.105, 0.408, ink.silk, 0.065);
    });
  });

  for (const [x, y, depth] of [[-3.71, -1.63, 1.64], [0.99, 0.65, 1.57]]) {
    box(x, y, boardTop, 0.39, depth, 0.24, { top: ink.chipEdge, front: ink.plastic, right: ink.metal, edge: ink.silk });
    line([x + 0.15, y + 0.07, 0.407], [x + 0.15, y + depth - 0.07, 0.407], ink.plastic, 0.07);
    for (let pin = 0; pin < 15; pin++) {
      const p = y + 0.115 + pin * (depth - 0.23) / 14;
      line([x + 0.26, p, 0.411], [x + 0.37, p, 0.411], ink.bright, 0.05);
    }
  }

  for (const [x0, y0, count] of [[-3.1, -1.68, 8], [-2.96, 1.67, 9], [0.05, -1.76, 10], [2.32, -0.73, 7], [0.08, 1.19, 5]]) {
    for (let i = 0; i < count; i++) {
      const x = x0 + (i % 5) * 0.185;
      const y = y0 + Math.floor(i / 5) * 0.22 + (i % 2) * 0.04;
      box(x, y, boardTop, 0.105, 0.125, 0.077, { top: ink.plastic, front: ink.solder });
      dot(x, y + 0.062, 0.244, ink.solder, 0.055);
      dot(x + 0.105, y + 0.062, 0.244, ink.contact, 0.055);
    }
  }

  function usbFace(u, v) {
    if (u < 0.1 || u > 0.9 || v < 0.08 || v > 0.93) return ink.bright;
    if (v > 0.44 && v < 0.57) return ink.metal;
    if ((v > 0.22 && v < 0.29) || (v > 0.71 && v < 0.78)) return ink.contact;
    return ink.cavities;
  }

  function ethernetFace(u, v) {
    if (u < 0.1 || u > 0.9 || v < 0.07 || v > 0.94) return ink.bright;
    if (v > 0.78 && v < 0.85) return ink.contact;
    if (v < 0.29 && (u < 0.33 || u > 0.67)) return ink.metal;
    return ink.cavities;
  }

  for (const y of [-2.72, -1.33]) {
    box(2.74, y, boardTop, 1.72, 1.31, 1.43, { top: ink.cap, front: ink.metal, right: usbFace, edge: ink.bright });
    line([2.98, y + 0.11, 1.6], [4.3, y + 0.11, 1.6], ink.chipEdge);
    line([3.03, y + 0.97, 1.6], [4.25, y + 0.97, 1.6], ink.metal);
  }
  box(2.34, 1.02, boardTop, 2.09, 1.55, 1.43, { top: ink.cap, front: ink.metal, right: ethernetFace, edge: ink.bright });
  line([2.55, 1.18, 1.6], [4.24, 1.18, 1.6], ink.chipEdge);
  line([2.55, 2.42, 1.6], [4.24, 2.42, 1.6], ink.chipEdge);

  const slot = (u, v) => u > 0.12 && u < 0.88 && v > 0.25 && v < 0.76 ? ink.cavities : ink.bright;
  box(-3.24, 2.32, boardTop, 0.71, 0.64, 0.29, { top: ink.cap, front: slot, right: ink.metal, edge: ink.bright });
  box(-1.47, 2.03, boardTop, 1.38, 0.89, 0.61, { top: ink.cap, front: slot, right: ink.metal, edge: ink.bright });
  line([-1.36, 2.24, 0.779], [-0.2, 2.24, 0.779], ink.chipEdge);

  const jack = (u, v) => (u - 0.5) ** 2 + (v - 0.52) ** 2 < 0.13 ? ink.cavities : ink.metal;
  box(0.83, 2.18, boardTop, 0.7, 0.72, 0.52, { top: ink.plastic, front: jack, right: ink.metal, edge: ink.chipEdge });
  return points;
}

function beginBoard(canvas, context) {
  const viewport = canvas.parentElement;
  const motion = document.getElementById('board-motion');
  const preference = matchMedia('(prefers-reduced-motion: reduce)');
  const points = buildModel();
  const monospace = getComputedStyle(canvas).getPropertyValue('--mono').trim();
  let layout;
  let elapsed = 0;
  let lastFrame = 0;
  let scheduled = 0;
  let visible = false;
  let playing = !preference.matches;

  function draw() {
    if (!layout) return;
    const { width, height, columns, rows, cellWidth, cellHeight, scale, depths, cells } = layout;
    const yaw = 0.68 + 0.24 * Math.sin(elapsed / 3100);
    const pitch = 0.65 + 0.072 * Math.sin(elapsed / 3100 + 0.48);
    const cy = Math.cos(yaw);
    const sy = Math.sin(yaw);
    const cp = Math.cos(pitch);
    const sp = Math.sin(pitch);
    const offsetX = columns / 2;
    const offsetY = rows / 2 + 0.18;
    depths.fill(-Infinity);
    cells.fill(null);

    for (const point of points) {
      const receding = point.x * sy + point.y * cy;
      const column = Math.floor(offsetX + (point.x * cy - point.y * sy) * scale / cellWidth);
      const row = Math.floor(offsetY + (receding * sp - point.z * cp) * scale / cellHeight);
      if (column < 0 || column >= columns || row < 0 || row >= rows) continue;
      const depth = receding * cp + point.z * sp + point.priority;
      const index = row * columns + column;
      if (depth >= depths[index]) {
        depths[index] = depth;
        cells[index] = point;
      }
    }

    context.clearRect(0, 0, width, height);
    for (let row = 0; row < rows; row++) {
      let column = 0;
      while (column < columns) {
        const point = cells[row * columns + column];
        if (!point || point.glyph === ' ') {
          column++;
          continue;
        }
        const start = column;
        const color = point.color;
        let text = '';
        while (column < columns && cells[row * columns + column]?.color === color) {
          text += cells[row * columns + column].glyph;
          column++;
        }
        context.fillStyle = color;
        context.fillText(text, (width - columns * cellWidth) / 2 + start * cellWidth, (row + 0.5) * cellHeight);
      }
    }
  }

  function resize() {
    const width = viewport.clientWidth;
    const height = viewport.clientHeight;
    if (!width || !height) return;
    const ratio = Math.min(window.devicePixelRatio || 1, 2);
    const fontSize = Math.min(10.75, Math.max(5, width / 70));
    canvas.width = Math.round(width * ratio);
    canvas.height = Math.round(height * ratio);
    context.setTransform(ratio, 0, 0, ratio, 0, 0);
    context.font = `500 ${fontSize}px ${monospace}`;
    context.textBaseline = 'middle';
    const cellWidth = context.measureText('M').width;
    const cellHeight = fontSize * 1.03;
    const columns = Math.floor(width / cellWidth);
    const rows = Math.floor(height / cellHeight);
    layout = {
      width, height, columns, rows, cellWidth, cellHeight,
      scale: Math.min(width / 11.2, height / 7.25),
      depths: new Float32Array(rows * columns), cells: new Array(rows * columns),
    };
    draw();
  }

  function advance(now) {
    scheduled = 0;
    if (!lastFrame || now - lastFrame >= frameInterval) {
      if (lastFrame) elapsed += Math.min(now - lastFrame, 150);
      lastFrame = now;
      draw();
    }
    schedule();
  }

  function schedule() {
    if (playing && visible && !document.hidden) {
      if (!scheduled) scheduled = requestAnimationFrame(advance);
    } else {
      cancelAnimationFrame(scheduled);
      scheduled = 0;
      lastFrame = 0;
    }
  }

  function setPlaying(value) {
    playing = value;
    motion.textContent = playing ? 'Pause rotation' : 'Play rotation';
    schedule();
  }

  document.getElementById('board-fallback').hidden = true;
  document.getElementById('board-caption-fallback').hidden = true;
  canvas.hidden = false;
  motion.hidden = false;
  setPlaying(playing);
  resize();

  motion.addEventListener('click', () => setPlaying(!playing));
  preference.addEventListener('change', ({ matches }) => { if (matches) setPlaying(false); });
  document.addEventListener('visibilitychange', schedule);
  const visibility = new IntersectionObserver(([entry]) => {
    visible = entry.isIntersecting;
    schedule();
  });
  visibility.observe(viewport);
  new ResizeObserver(resize).observe(viewport);
  document.fonts?.ready.then(resize);
}

const canvas = document.getElementById('pi-board');
const context = canvas.getContext('2d');
if (context) beginBoard(canvas, context);
