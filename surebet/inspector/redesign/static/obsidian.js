import { bookInfo, fmt, h } from './core.js';

export function coverage(events) {
  const sources = [];
  let peak = 0, total = 0;
  for (const [source, count] of Object.entries(events ?? {})) {
    if (!source.endsWith('/prematch')) continue;
    if (!Number.isSafeInteger(count) || count < 0) return null;
    sources.push([bookInfo(source.split('/')[0]).name, count]);
    peak = Math.max(peak, count);
    total += count;
  }
  return sources.length ? { sources, total, peak } : null;
}

// Change the actual value immediately; never interpolate a price or a count.
function roll(node, value) {
  const next = fmt.num(value);
  if (node.textContent === next) return;
  node.textContent = next;
  if (!matchMedia('(prefers-reduced-motion: reduce)').matches) {
    node.animate([{ opacity: .48, transform: 'translateY(4px)' }, { opacity: 1, transform: 'none' }],
      { duration: 360, easing: 'cubic-bezier(.2,.8,.25,1)' });
  }
}

export function updateTelemetry(root, state, offers, data) {
  const available = state !== 'unavailable';
  const sample = available && coverage(data?.counts?.events);
  const [count, runs, events] = root.querySelectorAll('strong');
  root.setAttribute('aria-busy', 'false');
  roll(count, available ? offers : null);
  roll(runs, available ? data?.runs : null);
  roll(events, sample?.total);
  const chart = root.lastElementChild;
  if (!sample) {
    chart.replaceChildren(h('small', 'Rozpis zdrojov nie je dostupný'));
    return;
  }
  sample.sources.forEach(([name, value], i) => {
    let cell = chart.children[i];
    if (cell?.dataset.source !== name) {
      cell?.remove();
      cell = h('div', { dataset: { source: name } }, h('span', name), h('b'), h('i', { 'aria-hidden': 'true' }));
      chart.insertBefore(cell, chart.children[i] ?? null);
    }
    roll(cell.children[1], value);
    cell.lastElementChild.style.transform = `scaleX(${value / (sample.peak || 1)})`;
  });
  while (chart.childElementCount > sample.sources.length) chart.lastElementChild.remove();
}

// Two static plates. Only the compositor moves them, not the polling/render loop.
export function drawArtwork(orbit, spectrum) {
  const planet = orbit.getContext('2d'), field = spectrum.getContext('2d');
  if (!planet || !field) return;
  const tau = 2 * Math.PI;
  planet.translate(260, 210);
  planet.rotate(-.43);
  for (let y = -115; y <= 115; y += 6) {
    for (let x = -115; x <= 115; x += 6) {
      const z = Math.sqrt(116 ** 2 - x * x - y * y);
      if (!Number.isFinite(z)) continue;
      const light = Math.max(.09, (-x - y + z * .5) / 170);
      planet.fillStyle = '#eceaf9';
      planet.beginPath();
      planet.arc(x, y + Math.sin(x / 44) * z / 9, .55 + 2.45 * light, 0, tau);
      planet.fill();
    }
  }
  for (let i = 0; i < 32; i++) {
    planet.strokeStyle = i === 6 ? '#fff' : i % 4 ? '#bcb1ff33' : '#f8cc9844';
    planet.beginPath();
    planet.ellipse(0, 0, 212 + i * 1.65, 36 + i * .65, .025 * Math.sin(i / 7), -1.02, Math.PI + 1.02);
    planet.stroke();
  }
  for (let x = 0; x < spectrum.width; x += 5) {
    const t = x / spectrum.width;
    const center = 132 - 48 * Math.sin(t * tau - 2.6);
    const width = 8 + 65 * Math.cos(t * 11) ** 2;
    for (let j = -26; j <= 26; j++) {
      const k = j / 26;
      const y = center + k * width + 15 * Math.sin(k * 4 + t * 9);
      field.fillStyle = j < -7 ? '#b49aff' : j > 6 ? '#ffc086' : '#f8f6ff';
      field.globalAlpha = (1 - Math.abs(k)) * (.3 + .7 * Math.random());
      field.fillRect(x, y, 2.2, 2.2);
      field.globalAlpha *= .48;
      field.fillRect(x, y + (Math.random() - .5) * 112, 1.6, 1.6);
    }
  }
}
