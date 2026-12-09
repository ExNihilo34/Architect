// The background animation: columns of half-width katakana and digits falling in the accent
// colour. It runs behind the sign-in and setup screens and behind the main pane (the new-chat
// screen and the margins of a conversation). A CSS mask (.rain in app.css) keeps it out from
// behind text. Two strengths (Settings → General → Background animation):
//   quiet: sparse, slow, very low alpha (about 6-8 % visible), heads only slightly brighter;
//   full:  denser and faster, clearly visible trails with a bright head, as in the film.
// <= 24 fps, devicePixelRatio aware, pauses when the page is hidden, and does nothing under
// prefers-reduced-motion.

const GLYPHS = 'ｱｲｳｴｵｶｷｸｹｺｻｼｽｾｿﾀﾁﾂﾃﾄﾅﾆﾇﾈﾉﾊﾋﾌﾍﾎﾏﾐﾑﾒﾓﾔﾕﾖﾗﾘﾙﾚﾛﾜｦﾝ0123456789';
const FRAME_MS = 1000 / 24;

function accentRGB() {
  const v = getComputedStyle(document.documentElement).getPropertyValue('--accent').trim() || '#3dd68c';
  const m = /^#?([0-9a-f]{6})$/i.exec(v);
  const n = m ? parseInt(m[1], 16) : 0x3dd68c;
  return `${(n >> 16) & 255}, ${(n >> 8) & 255}, ${n & 255}`;
}

export const RAIN_LEVELS = {
  quiet: { density: 0.32, speed: [0.05, 0.09], length: [6, 14], head: 0.16, trail: 0.1, flicker: 0.02, headRGB: null },
  full: { density: 0.62, speed: [0.12, 0.2], length: [9, 22], head: 0.85, trail: 0.42, flicker: 0.06, headRGB: '214, 255, 232' },
};

/** The level a settings object asks for: 'off' | 'quiet' | 'full'. */
export function rainLevel(settings) {
  if (!settings || settings.digitalRain === false) return 'off';
  return settings.rainStrength === 'full' ? 'full' : 'quiet';
}

/** Start the animation on a canvas. Returns {stop()}. enabled=false (or level 'off') draws nothing. */
export function startRain(canvas, { enabled = true, level = 'quiet' } = {}) {
  const look = RAIN_LEVELS[level] || (level === 'off' ? null : RAIN_LEVELS.quiet);
  if (!look) enabled = false;
  if (!canvas) return { stop() {} };
  const reduce = enabled && canvas.getContext ? matchMedia('(prefers-reduced-motion: reduce)') : null;
  if (!reduce || reduce.matches) {
    canvas.hidden = true;
    return { stop() {} };
  }
  canvas.hidden = false;
  const ctx = canvas.getContext('2d');
  const rgb = accentRGB();
  const size = 15; // CSS px per glyph cell
  let w = 0;
  let hgt = 0;
  let dpr = 1;
  let columns = [];
  let raf = 0;
  let last = 0;
  let stopped = false;

  function makeDrop(col, initial) {
    const rows = Math.ceil(hgt / size);
    return {
      x: col * size + size / 2,
      y: initial ? Math.random() * rows : -Math.random() * rows * 0.6,
      speed: look.speed[0] + Math.random() * look.speed[1], // rows per frame
      length: look.length[0] + Math.floor(Math.random() * look.length[1]),
      chars: Array.from({ length: 24 }, () => GLYPHS[(Math.random() * GLYPHS.length) | 0]),
    };
  }

  function resize() {
    dpr = Math.min(2, window.devicePixelRatio || 1);
    w = canvas.clientWidth;
    hgt = canvas.clientHeight;
    canvas.width = Math.round(w * dpr);
    canvas.height = Math.round(hgt * dpr);
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.font = `${size - 2}px ui-monospace, "Cascadia Mono", "SF Mono", Menlo, Consolas, monospace`;
    ctx.textAlign = 'center';
    ctx.textBaseline = 'top';
    const count = Math.ceil(w / size);
    columns = [];
    for (let c = 0; c < count; c++) {
      if (Math.random() < look.density) columns.push(makeDrop(c, true));
    }
  }

  function draw() {
    ctx.clearRect(0, 0, w, hgt);
    const rows = hgt / size;
    for (const d of columns) {
      d.y += d.speed;
      if (Math.random() < look.flicker) d.chars[(Math.random() * d.chars.length) | 0] = GLYPHS[(Math.random() * GLYPHS.length) | 0];
      const head = Math.floor(d.y);
      for (let i = 0; i < d.length; i++) {
        const row = head - i;
        if (row < 0 || row > rows) continue;
        const fade = 1 - i / d.length;
        const alpha = i === 0 ? look.head : look.trail * fade;
        ctx.fillStyle = `rgba(${i === 0 && look.headRGB ? look.headRGB : rgb}, ${alpha.toFixed(3)})`;
        ctx.fillText(d.chars[(row + d.chars.length * 4) % d.chars.length], d.x, row * size);
      }
      if (head - d.length > rows) Object.assign(d, makeDrop(Math.round((d.x - size / 2) / size), false));
    }
  }

  function loop(t) {
    if (stopped) return;
    raf = requestAnimationFrame(loop);
    if (t - last < FRAME_MS) return;
    last = t;
    draw();
  }

  const onVisibility = () => {
    cancelAnimationFrame(raf);
    if (!document.hidden && !stopped) raf = requestAnimationFrame(loop);
  };
  const onReduce = () => { if (reduce.matches) { stop(); canvas.hidden = true; } };
  const ro = new ResizeObserver(() => resize());
  ro.observe(canvas);
  document.addEventListener('visibilitychange', onVisibility);
  reduce.addEventListener?.('change', onReduce);
  resize();
  draw();
  raf = requestAnimationFrame(loop);

  function stop() {
    stopped = true;
    cancelAnimationFrame(raf);
    ctx.clearRect(0, 0, w, hgt);
    ro.disconnect();
    document.removeEventListener('visibilitychange', onVisibility);
    reduce.removeEventListener?.('change', onReduce);
  }
  return { stop };
}
