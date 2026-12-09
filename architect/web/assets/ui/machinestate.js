// Settings → Machines: the words and numbers the page shows, from GET /api/machines
// (architect/cluster.py Cluster.view). No DOM in here, so tests/web/machines.test.mjs can run it.

/** [dot class, short label] for each state of a paired machine (cluster.py HelperLink.view). */
export const MACHINE_STATES = Object.freeze({
  ready: ['ok', 'Ready'],
  working: ['ok pulse', 'Working'],
  busy: ['warn', 'Busy'],
  installing: ['warn pulse', 'Getting ready'],
  waiting: ['warn', 'Waiting'],
  paused: ['', 'Not used'],
  off: ['warn', 'Not lending'],
  problem: ['err', 'Needs attention'],
  offline: ['err', 'Can’t be reached'],
});

/** {dot, label, text} for a machine: text is the full sentence the PC sent (stateText). */
export function machineState(m) {
  const [dot, label] = MACHINE_STATES[m?.state] || ['', 'Unknown'];
  return { dot, label, text: (m && m.stateText) || label };
}

/** Can a model use this machine right now? */
export const machineUsable = (m) => m?.state === 'ready' || m?.state === 'working';

const OS_NAMES = { macos: 'Mac', windows: 'Windows PC', linux: 'Linux computer' };
/** "Mac", "Windows PC"… for a machine's system (cluster.py os_key). */
export const osName = (os) => OS_NAMES[os] || 'Computer';

/**
 * The bar of memory for models: this machine first, then every machine a model can use now.
 * {total, segments: [{id, name, bytes, mine, share}]}; share is the part of the bar (0..1).
 */
export function poolSegments(view) {
  const me = view?.this || {};
  // This machine counts what a model run here uses (pool.thisBytes: its graphics memory), not
  // what it lends the others (this.memory, which can include its RAM).
  const own = Number.isFinite(view?.pool?.thisBytes) ? view.pool.thisBytes : me.memory?.bytes || 0;
  const list = [{ id: me.id || 'this', name: me.name || 'This machine', bytes: Math.max(0, own), mine: true }];
  for (const m of view?.machines || []) {
    if (machineUsable(m)) list.push({ id: m.id, name: m.name, bytes: Math.max(0, m.memory?.bytes || 0), mine: false });
  }
  const total = list.reduce((sum, s) => sum + s.bytes, 0);
  return { total, segments: list.map((s) => ({ ...s, share: total ? s.bytes / total : 0 })) };
}

/** The sentence under the pool's total. fmt formats bytes ("48 GB"). */
export function poolLine(view, fmt) {
  const { segments } = poolSegments(view);
  const paired = (view?.machines || []).length;
  if (segments.length > 1) {
    const n = segments.length - 1;
    return `This machine plus ${n} other machine${n === 1 ? '' : 's'}. A model too big for this machine alone runs across them.`;
  }
  if (paired) return 'None of your other machines can help right now (see below). Models run on this machine alone.';
  return `Only this machine (${fmt(segments[0].bytes)}) so far. Add your other computers to run bigger models.`;
}

/** "Apple M5 Pro · 48 GB" for what a machine lends (cluster.py model_memory). */
export function memoryText(mem, fmt) {
  if (!mem || !mem.bytes) return '';
  const kind = mem.kind === 'cpu' ? 'processor and memory' : mem.label || 'graphics';
  return `${kind} · ${fmt(mem.bytes)}`;
}

/** "9:58" for a pairing code's time left. */
export function countdown(seconds) {
  const s = Math.max(0, Math.floor(Number(seconds) || 0));
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`;
}

/** The six digits of a typed code ("482 913", "482-913"); "" until there are exactly six. */
export function codeDigits(text) {
  const digits = String(text ?? '').replace(/[^0-9]/g, '');
  return digits.length === 6 ? digits : '';
}

/** A typed code as it is shown while typing: "482 913" (at most six digits). */
export function formatCodeInput(text) {
  const digits = String(text ?? '').replace(/[^0-9]/g, '').slice(0, 6);
  return digits.length > 3 ? `${digits.slice(0, 3)} ${digits.slice(3)}` : digits;
}

/** Where a model runs (ModelSettings.placement), as the model's settings offer it. */
export const PLACEMENTS = Object.freeze([
  { value: '', label: 'Auto' },
  { value: 'local', label: 'This machine' },
  { value: 'pool', label: 'All machines' },
]);

/** The explanation under "Where it runs" for the choice made. */
export function placementText(value) {
  if (value === 'local') return 'Always on this machine alone, even when it doesn’t fit well.';
  if (value === 'pool') return 'Always across your machines that are ready. Slower to answer than one machine when the model would fit here.';
  return 'Across your machines only when it wouldn’t run well on this machine alone.';
}
