// Architect icon set: one hand-drawn family on a 24 px grid, 1.75 px stroke, round caps and joins,
// drawn in currentColor. Shown at 16 or 18 px. Pure strings so markdown.js and tests can use it.

const P = (d) => `<path d="${d}"/>`;
const C = (cx, cy, r) => `<circle cx="${cx}" cy="${cy}" r="${r}"/>`;
const R = (x, y, w, h, rx) => `<rect x="${x}" y="${y}" width="${w}" height="${h}" rx="${rx}"/>`;
const DOT = (cx, cy, r = 1.35) => `<circle cx="${cx}" cy="${cy}" r="${r}" fill="currentColor" stroke="none"/>`;
const THUMB = P('M7.5 10.5 11 4.3a1.9 1.9 0 0 1 3.5 1.3l-.9 3.9h4.6a2 2 0 0 1 2 2.4l-1.3 6.4a2 2 0 0 1-2 1.7H7.5z')
  + P('M7.5 10.5H5A1.5 1.5 0 0 0 3.5 12v6.5A1.5 1.5 0 0 0 5 20h2.5z');

function gearPath() {
  // Eight rounded teeth around a ring; generated once so the geometry is exact.
  const pts = [];
  const teeth = 8;
  for (let i = 0; i < teeth; i++) {
    const a = (i / teeth) * Math.PI * 2;
    const deg = Math.PI / 180;
    pts.push([a - 15 * deg, 6.9], [a - 8.5 * deg, 9.2], [a + 8.5 * deg, 9.2], [a + 15 * deg, 6.9]);
  }
  const xy = pts.map(([a, r]) => `${(12 + r * Math.sin(a)).toFixed(2)} ${(12 - r * Math.cos(a)).toFixed(2)}`);
  return `M${xy.join('L')}Z`;
}

const ICONS = {
  plus: P('M12 5v14M5 12h14'),
  arrowUp: P('M12 19V5.5M6.5 11 12 5.5l5.5 5.5'),
  arrowDown: P('M12 5v13.5M6.5 13l5.5 5.5 5.5-5.5'),
  stop: '<rect x="6" y="6" width="12" height="12" rx="2.5" fill="currentColor" stroke="none"/>',
  chevronDown: P('m7 10 5 5 5-5'),
  chevronUp: P('m7 14 5-5 5 5'),
  chevronRight: P('m10 7 5 5-5 5'),
  chevronLeft: P('m14 7-5 5 5 5'),
  check: P('m5 12.5 4.5 4.5L19 7.5'),
  x: P('M6.5 6.5l11 11M17.5 6.5l-11 11'),
  copy: R(8.5, 8.5, 11.5, 11.5, 2.5) + P('M15.5 8.5V6.5A2.5 2.5 0 0 0 13 4H6.5A2.5 2.5 0 0 0 4 6.5V13a2.5 2.5 0 0 0 2.5 2.5h2'),
  retry: P('M4.5 12a7.5 7.5 0 1 0 2.2-5.3L4.5 9') + P('M4.5 4.5V9H9'),
  more: DOT(6, 12) + DOT(12, 12) + DOT(18, 12),
  star: P('M12 3.8l2.5 5.1 5.6.8-4.05 3.95.95 5.6L12 16.6l-5 2.65.95-5.6L3.9 9.7l5.6-.8z'),
  starFilled: '<path fill="currentColor" d="M12 3.8l2.5 5.1 5.6.8-4.05 3.95.95 5.6L12 16.6l-5 2.65.95-5.6L3.9 9.7l5.6-.8z"/>',
  pencil: P('M4.5 19.5h3.8L19 8.8a2.7 2.7 0 0 0-3.8-3.8L4.5 15.7z') + P('m13.5 6.7 3.8 3.8'),
  trash: P('M4.5 7h15M10 11v6M14 11v6') + P('M6.5 7l.8 11.2A2 2 0 0 0 9.3 20h5.4a2 2 0 0 0 2-1.8L17.5 7') + P('M9.5 7V5.2c0-.7.5-1.2 1.2-1.2h2.6c.7 0 1.2.5 1.2 1.2V7'),
  search: C(11, 11, 6.5) + P('m20 20-4.4-4.4'),
  sidebar: R(3.5, 4.5, 17, 15, 3) + P('M9.5 4.5v15'),
  compose: P('M11.5 4.5H7A2.5 2.5 0 0 0 4.5 7v10A2.5 2.5 0 0 0 7 19.5h10a2.5 2.5 0 0 0 2.5-2.5v-4.5') + P('M17.4 4.1a1.95 1.95 0 0 1 2.75 2.75L13 14l-3.6.95.95-3.6z'),
  gear: P(gearPath()) + C(12, 12, 2.6),
  menu: P('M4 8.5h16M4 15.5h16'),
  image: R(3.5, 4.5, 17, 15, 3) + C(9, 10, 1.6) + P('m20.5 15.5-4.5-4.5-8.5 8.5'),
  code: P('m8 8-4 4 4 4M16 8l4 4-4 4M13.5 5.5l-3 13'),
  fileText: P('M13.5 3.5H7.5a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2h9a2 2 0 0 0 2-2V8.5z') + P('M13.5 3.5v5h5M9 13h6M9 16.5h4'),
  lightbulb: P('M9.5 17.5h5M10.5 20.5h3') + P('M12 3.5a5.8 5.8 0 0 0-3.4 10.5c.6.5.9 1.1.9 1.8v1.7h5v-1.7c0-.7.3-1.3.9-1.8A5.8 5.8 0 0 0 12 3.5z'),
  book: P('M12 6.8C10.4 5.5 8 4.8 4.5 4.8v13c3.5 0 5.9.7 7.5 2 1.6-1.3 4-2 7.5-2v-13c-3.5 0-5.9.7-7.5 2z') + P('M12 6.8v13'),
  alert: C(12, 12, 8.5) + P('M12 7.8v4.7') + DOT(12, 15.9, 1.1),
  warning: P('M10.3 4.6 3.4 16.8A2 2 0 0 0 5.1 19.8h13.8a2 2 0 0 0 1.7-3L13.7 4.6a2 2 0 0 0-3.4 0z') + P('M12 9.5v4') + DOT(12, 16.6, 1.05),
  info: C(12, 12, 8.5) + P('M12 11v5.2') + DOT(12, 8, 1.1),
  globe: C(12, 12, 8.5) + P('M3.5 12h17') + P('M12 3.5c2.2 2.4 3.4 5.2 3.4 8.5s-1.2 6.1-3.4 8.5c-2.2-2.4-3.4-5.2-3.4-8.5S9.8 5.9 12 3.5z'),
  phone: R(7, 3, 10, 18, 2.5) + P('M11 17.8h2'),
  chip: R(7, 7, 10, 10, 2) + P('M10 3.5V7M14 3.5V7M10 17v3.5M14 17v3.5M3.5 10H7M3.5 14H7M17 10h3.5M17 14h3.5'),
  terminal: R(3.5, 4.5, 17, 15, 3) + P('m7.5 9.5 3 2.5-3 2.5M12.5 15h4'),
  sliders: P('M4 7.5h9M17 7.5h3M4 16.5h3M11 16.5h9') + C(15, 7.5, 2) + C(9, 16.5, 2),
  cube: P('M12 3.2 19.8 7.5v9L12 20.8 4.2 16.5v-9z') + P('M12 12l7.8-4.5M12 12v8.8M12 12 4.2 7.5'),
  download: P('M12 4v11M7 10.5l5 5 5-5M5 20h14'),
  folder: P('M3.5 7.5a2 2 0 0 1 2-2h3.8l2 2.5h7.2a2 2 0 0 1 2 2v7.5a2 2 0 0 1-2 2h-13a2 2 0 0 1-2-2z'),
  drive: R(3.5, 6.5, 17, 11, 2.5) + P('M3.5 13.5h17') + DOT(16.5, 15.5, 1.05),
  refresh: P('M19.5 11A7.6 7.6 0 0 0 6 7.2L4.5 8.8') + P('M4.5 4.5v4.3h4.3') + P('M4.5 13A7.6 7.6 0 0 0 18 16.8l1.5-1.6') + P('M19.5 19.5v-4.3h-4.3'),
  external: P('M14 4.5h5.5V10M19.5 4.5 11 13') + P('M17.5 14v3.5a2 2 0 0 1-2 2h-9a2 2 0 0 1-2-2v-9a2 2 0 0 1 2-2H10'),
  logout: P('M9.5 4.5h-3a2 2 0 0 0-2 2v11a2 2 0 0 0 2 2h3') + P('m15.5 8 4 4-4 4M19.5 12H9.5'),
  share: P('M12 3.5v11M8 7.5l4-4 4 4') + P('M8.5 10.5H7a2 2 0 0 0-2 2V18a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2v-5.5a2 2 0 0 0-2-2h-1.5'),
  monitor: R(3.5, 4.5, 17, 12, 2.5) + P('M9 20h6M12 16.5V20'),
  machines: R(3.5, 4, 17, 7, 2) + R(3.5, 13, 17, 7, 2) + DOT(7.5, 7.5) + DOT(7.5, 16.5) + P('M12 7.5h4.5M12 16.5h4.5'),
  council: C(12, 8.5, 3) + P('M6.5 19.5c.7-2.9 2.9-4.7 5.5-4.7s4.8 1.8 5.5 4.7') + C(5.5, 9.5, 2.1)
    + P('M2.5 17.5c.4-1.8 1.6-3.1 3.3-3.4') + C(18.5, 9.5, 2.1) + P('M21.5 17.5c-.4-1.8-1.6-3.1-3.3-3.4'),
  eject: P('M12 5.5 18.5 13h-13z') + P('M5.5 17.5h13'),
  lock: R(5, 10.5, 14, 9.5, 2.5) + P('M8.5 10.5V8a3.5 3.5 0 0 1 7 0v2.5'),
  clock: C(12, 12, 8.5) + P('M12 7.5V12l3 2'),
  link: P('M10 14a4 4 0 0 0 5.7 0l3-3a4 4 0 0 0-5.7-5.7l-1 1') + P('M14 10a4 4 0 0 0-5.7 0l-3 3a4 4 0 0 0 5.7 5.7l1-1'),
  memory: R(3.5, 7, 17, 10, 2) + P('M7.5 7v10M12 7v10M16.5 7v10'),
  users: C(12, 8.5, 3.5) + P('M5 19.5c.8-3.4 3.6-5.5 7-5.5s6.2 2.1 7 5.5'),
  tool: P('M14.6 6.3a4 4 0 0 0-5.3 5.2l-5 5a1.9 1.9 0 0 0 2.7 2.7l5-5a4 4 0 0 0 5.2-5.3l-2.4 2.4-2.6-.6-.6-2.6z'),
  thinking: P('M12 4.5a7.5 7.5 0 1 0 6.9 10.4') + P('M12 8v4l2.5 1.5'),
  thread: C(6.5, 6, 2.25) + C(17, 17.5, 2.25) + P('M6.5 8.25v5.25a4 4 0 0 0 4 4h4.25'),
  checklist: P('m4.5 7 1.75 1.75L9.5 5.5M13 7.25h6.5M4.5 16.25 6.25 18l3.25-3.25M13 16.5h6.5'),
  bookmark: P('M7.5 4.5h9a1 1 0 0 1 1 1v14l-5.5-3.75-5.5 3.75v-14a1 1 0 0 1 1-1z'),
  layers: P('m12 4.5 8 4-8 4-8-4z') + P('m4 12.5 8 4 8-4') + P('m4 16 8 4 8-4'),
  chat: P('M5.5 5.5h13a2 2 0 0 1 2 2v7.5a2 2 0 0 1-2 2H12l-4.5 3.5V17h-2a2 2 0 0 1-2-2V7.5a2 2 0 0 1 2-2z'),
  pause: P('M9 6.5v11M15 6.5v11'),
  play: P('M8.5 6.2v11.6a.6.6 0 0 0 .9.5l9.2-5.8a.6.6 0 0 0 0-1L9.4 5.7a.6.6 0 0 0-.9.5z'),
  mic: R(9, 3, 6, 11.5, 3) + P('M5.5 11.5a6.5 6.5 0 0 0 13 0M12 18v3M9 21h6'),
  micOff: R(9, 3, 6, 11.5, 3) + P('M5.5 11.5a6.5 6.5 0 0 0 13 0M12 18v3M9 21h6') + P('M4 4l16 16'),
  // Voice conversations (Architect 2.2): a sound wave.
  waveform: P('M4 10.5v3M8 7.5v9M12 4.5v15M16 7.5v9M20 10.5v3'),
  speaker: P('M4.5 9.5h3l4.5-4v13l-4.5-4h-3a1 1 0 0 1-1-1v-3a1 1 0 0 1 1-1z') + P('M15.5 9.2a4 4 0 0 1 0 5.6M18.2 6.5a7.8 7.8 0 0 1 0 11'),
  // Thumbs up and down: closed shapes, so a chosen one can be filled (app.css, .react-btn.is-on).
  thumbUp: THUMB,
  thumbDown: `<g transform="matrix(1 0 0 -1 0 24)">${THUMB}</g>`,
  question: C(12, 12, 8.5) + P('M9.75 9.75a2.25 2.25 0 1 1 3.4 1.95c-.75.45-1.15.95-1.15 1.8') + DOT(12, 16.4, 1.1),
};

/** SVG markup for an icon. size in px; extra class names optional. */
export function icon(name, size = 18, cls = '') {
  const body = ICONS[name];
  if (!body) throw new Error(`unknown icon ${name}`);
  return `<svg class="icon${cls ? ' ' + cls : ''}" width="${size}" height="${size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false">${body}</svg>`;
}

let gradId = 0;
/**
 * Architect's logo mark as inline SVG: a ring with one short "falling glyph" stroke that enters
 * through the top, right of centre (about a third of the radius), and fades out a third of the way
 * in. Same geometry as icons/favicon.svg and packaging/make_icons.py.
 */
export function logoMark(size = 18, cls = '') {
  const id = `og${++gradId}`;
  return `<svg class="logo-mark${cls ? ' ' + cls : ''}" width="${size}" height="${size}" viewBox="0 0 48 48" aria-hidden="true" focusable="false">` +
    `<defs><linearGradient id="${id}" gradientUnits="userSpaceOnUse" x1="0" y1="5" x2="0" y2="20.3">` +
    `<stop offset="0" style="stop-color:var(--accent)"/><stop offset="0.3" style="stop-color:var(--accent)"/>` +
    `<stop offset="1" style="stop-color:var(--accent);stop-opacity:0"/></linearGradient></defs>` +
    `<circle cx="24" cy="25.5" r="17.9" fill="none" style="stroke:var(--accent)" stroke-width="4.2"/>` +
    `<path d="M29.7 5V20.3" stroke="url(#${id})" stroke-width="${size <= 20 ? 3.2 : 2.8}" stroke-linecap="round"/></svg>`;
}

export const ICON_NAMES = Object.keys(ICONS);
