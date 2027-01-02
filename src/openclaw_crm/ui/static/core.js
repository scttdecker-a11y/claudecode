// Shared pieces: DOM building (text only, never innerHTML), the API client, formatting, icons, toasts,
// modals and the typeahead. Views live in views.js; the shell and router in main.js.

export const state = { boot: null, refresh: null };

// ---------- DOM ----------
export function h(tag, attrs, ...kids) {
  const el = document.createElement(tag);
  if (attrs) {
    for (const [k, v] of Object.entries(attrs)) {
      if (v == null || v === false) continue;
      if (k === 'class') el.className = v;
      else if (k === 'dataset') Object.assign(el.dataset, v);
      else if (k.startsWith('on') && typeof v === 'function') el.addEventListener(k.slice(2), v);
      else if (k === 'value') el.value = v;
      else if (k === 'checked') el.checked = !!v;
      else if (v === true) el.setAttribute(k, '');
      else el.setAttribute(k, String(v));
    }
  }
  add(el, kids);
  return el;
}
export function add(el, kids) {
  for (const k of [kids].flat(Infinity)) {
    if (k == null || k === false || k === '') continue;
    el.append(k instanceof Node ? k : String(k));
  }
  return el;
}
export const $ = (sel, root = document) => root.querySelector(sel);
export const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];

// ---------- icons (24px stroke paths) ----------
const ICONS = {
  home: 'M3 11 12 4l9 7|M5 10v10h5v-6h4v6h5V10',
  building: 'M4 21V5a1 1 0 0 1 1-1h9a1 1 0 0 1 1 1v16|M15 9h4a1 1 0 0 1 1 1v11|M3 21h18|M8 8h3|M8 12h3|M8 16h3',
  user: 'M12 12a4 4 0 1 0 0-8 4 4 0 0 0 0 8z|M4 21c0-4 3.6-6 8-6s8 2 8 6',
  kanban: 'M4 4h4v16H4z|M10 4h4v10h-4z|M16 4h4v13h-4z',
  dollar: 'M12 3v18|M16.5 7.5c-.8-1.3-2.4-2-4.5-2-2.6 0-4.5 1.3-4.5 3.2 0 4.3 9.5 2.2 9.5 6.6 0 2-2 3.3-5 3.3-2.3 0-4.1-.8-5-2.3',
  merge: 'M7 4v6a5 5 0 0 0 5 5h5|M7 20v-4|M14 12l3 3-3 3|M5 4h4',
  history: 'M3 12a9 9 0 1 0 3-6.7|M3 4v4h4|M12 7v5l3 2',
  search: 'M11 18a7 7 0 1 0 0-14 7 7 0 0 0 0 14z|M20 20l-4-4',
  plus: 'M12 5v14|M5 12h14',
  call: 'M5 4h4l2 5-2.5 1.5a11 11 0 0 0 5 5L15 13l5 2v4a1 1 0 0 1-1 1A16 16 0 0 1 4 5a1 1 0 0 1 1-1z',
  meeting: 'M4 6h16v14H4z|M4 10h16|M8 3v4|M16 3v4',
  email: 'M3 6h18v12H3z|M3 7l9 6 9-6',
  text: 'M4 5h16v11H8l-4 4z',
  invoice: 'M6 3h8l4 4v14H6z|M14 3v4h4|M9 13h6|M9 17h6',
  other: 'M12 8a4 4 0 1 0 0 8 4 4 0 0 0 0-8z',
  x: 'M6 6l12 12|M18 6 6 18',
  chevron: 'M9 6l6 6-6 6',
  alert: 'M12 3l9.5 17h-19z|M12 10v4|M12 17h.01',
  link: 'M10 14a4 4 0 0 0 5.7 0l3-3a4 4 0 0 0-5.7-5.7l-1 1|M14 10a4 4 0 0 0-5.7 0l-3 3a4 4 0 0 0 5.7 5.7l1-1',
  undo: 'M9 14 4 9l5-5|M4 9h10a6 6 0 0 1 0 12h-3',
  external: 'M14 4h6v6|M20 4l-9 9|M18 14v6H4V6h6',
  route: 'M6 19a2 2 0 1 0 0-4 2 2 0 0 0 0 4z|M18 9a2 2 0 1 0 0-4 2 2 0 0 0 0 4z|M8 17h6a3 3 0 0 0 0-6h-4a3 3 0 0 1 0-6h6',
  ban: 'M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18z|M5.6 5.6l12.8 12.8',
  clock: 'M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18z|M12 7v5l3 2',
  check: 'M5 12.5l4.5 4.5L19 7.5',
  flag: 'M5 21V4|M5 4h11l-2 4 2 4H5',
  arrow: 'M5 12h14|M13 6l6 6-6 6',
  network: 'M12 8a2.5 2.5 0 1 0 0-5 2.5 2.5 0 0 0 0 5z|M5 21a2.5 2.5 0 1 0 0-5 2.5 2.5 0 0 0 0 5z|M19 21a2.5 2.5 0 1 0 0-5 2.5 2.5 0 0 0 0 5z|M12 8v4|M12 12l-5.2 4.4|M12 12l5.2 4.4',
};
export function icon(name, size = 16) {
  const NS = 'http://www.w3.org/2000/svg';
  const svg = document.createElementNS(NS, 'svg');
  svg.setAttribute('viewBox', '0 0 24 24');
  svg.setAttribute('width', size);
  svg.setAttribute('height', size);
  svg.setAttribute('fill', 'none');
  svg.setAttribute('stroke', 'currentColor');
  svg.setAttribute('stroke-width', '1.8');
  svg.setAttribute('stroke-linecap', 'round');
  svg.setAttribute('stroke-linejoin', 'round');
  svg.setAttribute('aria-hidden', 'true');
  svg.setAttribute('class', 'icon');
  for (const d of (ICONS[name] || ICONS.other).split('|')) {
    const p = document.createElementNS(NS, 'path');
    p.setAttribute('d', d);
    svg.append(p);
  }
  return svg;
}

// ---------- API ----------
export class ApiError extends Error {
  constructor(message, code, status) { super(message); this.code = code; this.status = status; }
}
export async function api(name, args = {}) {
  const res = await fetch('/api/' + name, {
    method: 'POST', credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json', 'X-CRM-UI': '1' },
    body: JSON.stringify(args),
  });
  let data = {};
  try { data = await res.json(); } catch { /* empty body */ }
  if (!res.ok) throw new ApiError(cleanError(data.message || res.statusText), data.error, res.status);
  return data;
}
function cleanError(msg) {
  return String(msg || 'Something went wrong').replace(/^[a-z_]+: /, '');
}

// A write, then a toast that can undo it, then a refresh of the page.
export async function act(name, args, message, { refresh = true, undo = true } = {}) {
  try {
    const res = await api(name, args);
    toast(message, undo && res.batch_id ? [res.batch_id] : null);
    if (refresh && state.refresh) await state.refresh();
    return res;
  } catch (e) {
    toast(e.message, null, true);
    throw e;
  }
}
export async function undoBatches(batches) {
  try {
    for (const b of [...batches].reverse()) await api('crm_undo', { batch_id: b });
    toast('Undone');
  } catch (e) {
    toast(e.message, null, true);
  }
  if (state.refresh) await state.refresh();
}

// ---------- toasts ----------
export function toast(message, batches = null, error = false) {
  const box = $('#toasts');
  const t = h('div', { class: 'toast' + (error ? ' error' : '') }, h('span', { class: 'msg' }, message));
  const close = () => t.remove();
  if (batches && batches.length) {
    t.append(h('button', { type: 'button', onclick: () => { close(); undoBatches(batches); } }, 'Undo'));
  }
  t.append(h('button', { type: 'button', 'aria-label': 'Dismiss', onclick: close }, icon('x', 14)));
  box.append(t);
  setTimeout(close, error ? 9000 : 7000);
}

// ---------- formatting ----------
const MS_DAY = 86400000;
function dayNumber(iso) {
  const [y, m, d] = String(iso).slice(0, 10).split('-').map(Number);
  return Date.UTC(y, m - 1, d) / MS_DAY;
}
export function today() { return state.boot ? state.boot.today : new Date().toISOString().slice(0, 10); }
export function daysBetween(a, b) { return dayNumber(b) - dayNumber(a); }
export function addDays(iso, n) {
  const d = new Date(iso + 'T00:00:00Z');
  d.setUTCDate(d.getUTCDate() + n);
  return d.toISOString().slice(0, 10);
}
export function ago(iso) {
  if (!iso) return 'Never';
  const n = daysBetween(iso, today());
  if (n < 0) return 'In ' + until(-n);
  if (n === 0) return 'Today';
  if (n === 1) return 'Yesterday';
  if (n < 14) return n + ' days ago';
  if (n < 60) return Math.round(n / 7) + ' weeks ago';
  if (n < 730) return Math.round(n / 30.4) + ' months ago';
  return Math.round(n / 365) + ' years ago';
}
function until(n) {
  if (n === 1) return '1 day';
  if (n < 14) return n + ' days';
  if (n < 60) return Math.round(n / 7) + ' weeks';
  return Math.round(n / 30.4) + ' months';
}
export function shortAgo(days) {
  if (days == null) return '—';
  if (days < 1) return 'today';
  if (days < 60) return days + 'd';
  if (days < 730) return Math.round(days / 30.4) + 'mo';
  return Math.round(days / 365) + 'y';
}
const DF = new Intl.DateTimeFormat(undefined, { month: 'short', day: 'numeric', year: 'numeric', timeZone: 'UTC' });
const DF_SHORT = new Intl.DateTimeFormat(undefined, { month: 'short', day: 'numeric', timeZone: 'UTC' });
const MF = new Intl.DateTimeFormat(undefined, { month: 'long', year: 'numeric', timeZone: 'UTC' });
const LONG = new Intl.DateTimeFormat(undefined, { weekday: 'long', month: 'long', day: 'numeric', timeZone: 'UTC' });
function utcDate(iso) { return new Date(dayNumber(iso) * MS_DAY); }
export function fmtDate(iso, short = false) {
  if (!iso) return '';
  const d = utcDate(iso);
  return (short && iso.slice(0, 4) === today().slice(0, 4) ? DF_SHORT : DF).format(d);
}
export function fmtMonth(iso) { return MF.format(utcDate(iso)); }
export function fmtLong(iso) { return LONG.format(utcDate(iso)); }
export function fmtTime(at) {
  const m = /T(\d\d):(\d\d)/.exec(at || '');
  if (!m || (m[1] === '12' && m[2] === '00')) return '';
  const hr = Number(m[1]);
  return (hr % 12 || 12) + ':' + m[2] + (hr < 12 ? ' am' : ' pm');
}
export function money(v) {
  if (v == null || v === '') return '';
  return new Intl.NumberFormat(undefined, { style: 'currency', currency: 'USD', maximumFractionDigits: 0 }).format(v);
}
const LABELS = { pe_firm: 'PE firm', ceo: 'CEO', bank_consultant: 'Bank or consultant', qb: 'QuickBooks',
  warm_intro: 'Warm intro', sponsor_note: 'Sponsor note', thesis_match: 'Thesis match', 'No contact found': 'No contact' };
export function label(s) {
  if (s == null || s === '') return '';
  if (LABELS[s]) return LABELS[s];
  const t = String(s).replace(/_/g, ' ');
  return t.charAt(0).toUpperCase() + t.slice(1);
}
export function plural(n, one, many) { return n + ' ' + (n === 1 ? one : (many || one + 's')); }

// ---------- atoms ----------
function hash(s) { let x = 0; for (const c of String(s || '')) x = (x * 31 + c.charCodeAt(0)) >>> 0; return x; }
export function initials(name) {
  const words = String(name || '?').replace(/[^\p{L}\p{N}@ .'-]/gu, ' ').split(/[\s@.]+/).filter(Boolean);
  if (!words.length) return '?';
  return (words.length === 1 ? words[0].slice(0, 2) : words[0][0] + words[words.length - 1][0]).toUpperCase();
}
export function avatar(name, { square = false, size = '' } = {}) {
  return h('span', { class: `avatar av-${hash(name) % 8}${square ? ' sq' : ''}${size ? ' ' + size : ''}`, 'aria-hidden': 'true' },
    initials(name));
}
export function pill(value, extra = '') {
  if (!value) return null;
  return h('span', { class: `pill pill-${value}${extra ? ' ' + extra : ''}` }, label(value));
}
export function tier(t) { return t ? h('span', { class: `tier tier-${t}`, title: 'Tier ' + t }, t) : null; }
export function dot(recency) {
  const cls = { Active: 'Active', Recent: 'Recent', Dormant: 'Dormant' }[recency] || 'none';
  return h('span', { class: 'dot dot-' + cls, title: recency || '' });
}
export function dueText(row) {
  if (!row.due) return null;
  if (row.last_touch == null && row.overdue_by_days == null) return h('span', { class: 'due never' }, 'Never touched');
  return h('span', { class: 'due' }, icon('clock', 13), (row.overdue_by_days || 0) + 'd overdue');
}
export function orgLink(o, cls = 'name-link') {
  if (!o) return null;
  return h('a', { href: '#/org/' + o.id, class: cls }, o.name || 'Unnamed');
}
export function personLink(p, cls = 'name-link') {
  if (!p) return null;
  return h('a', { href: '#/person/' + p.id, class: cls }, p.name || 'Unnamed');
}
export function emptyState(title, text) {
  return h('div', { class: 'empty' }, h('strong', null, title), text || '');
}
export function card(title, body, { count = null, action = null, cls = '' } = {}) {
  return h('section', { class: 'card ' + cls },
    title ? h('div', { class: 'card-head' }, h('h2', null, title, count != null ? h('span', { class: 'count' }, ' ' + count) : null), action) : null,
    h('div', { class: 'card-body' }, body));
}
export function skeleton() {
  return h('div', null, h('div', { class: 'skeleton' }), h('div', { class: 'skeleton' }), h('div', { class: 'skeleton' }));
}
export function select(options, value, attrs = {}) {
  const el = h('select', { class: 'select', ...attrs });
  for (const o of options) {
    const [v, text] = Array.isArray(o) ? o : [o, label(o)];
    el.append(h('option', { value: v }, text));
  }
  el.value = value == null ? '' : value;
  return el;
}

// ---------- modal ----------
export function modal(title, body, { submit = 'Save', onSubmit, danger = false } = {}) {
  const prev = document.activeElement;
  const err = h('div', { class: 'form-error', role: 'alert' });
  const submitBtn = h('button', { type: 'submit', class: 'btn ' + (danger ? 'btn-danger' : 'btn-primary') }, submit);
  const form = h('form', { class: 'modal', role: 'dialog', 'aria-modal': 'true', 'aria-label': title },
    h('div', { class: 'modal-head' }, h('h2', null, title),
      h('button', { type: 'button', class: 'btn btn-ghost icon-btn', 'aria-label': 'Close', onclick: () => close() }, icon('x'))),
    h('div', { class: 'modal-body' }, body, err),
    h('div', { class: 'modal-foot' },
      h('button', { type: 'button', class: 'btn', onclick: () => close() }, 'Cancel'), submitBtn));
  const overlay = h('div', { class: 'overlay', onmousedown: (e) => { if (e.target === overlay) close(); } }, form);
  function close() {
    overlay.remove();
    document.removeEventListener('keydown', onKey, true);
    if (prev && prev.focus) prev.focus();
  }
  function onKey(e) { if (e.key === 'Escape') { e.stopPropagation(); close(); } }
  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    err.textContent = '';
    submitBtn.disabled = true;
    try {
      await onSubmit();
      close();
    } catch (ex) {
      err.textContent = ex.message;
    } finally {
      submitBtn.disabled = false;
    }
  });
  document.addEventListener('keydown', onKey, true);
  document.body.append(overlay);
  const first = form.querySelector('input:not([type=hidden]), select, textarea');
  (first || submitBtn).focus();
  return { close };
}
export function field(text, control, attrs = {}) {
  return h('label', { class: 'field', ...attrs }, h('span', null, text), control);
}

// ---------- typeahead: pick an org or person by name ----------
export function typeahead({ recordType = 'org', placeholder = 'Search…', value = null, onPick = null } = {}) {
  let picked = value;
  let items = [];
  let active = -1;
  let timer = null;
  let seq = 0;
  const input = h('input', { class: 'input', type: 'text', placeholder, autocomplete: 'off', role: 'combobox',
    'aria-expanded': 'false', 'aria-autocomplete': 'list' });
  if (value) input.value = value.name;
  const list = h('div', { class: 'ta-list', role: 'listbox', hidden: true });
  const wrap = h('div', { class: 'typeahead' }, input, list);
  function show(results) {
    items = results;
    active = results.length ? 0 : -1;
    list.replaceChildren(...results.map((r, i) => h('div', {
      class: 'palette-item', role: 'option', 'aria-selected': String(i === active),
      onmousedown: (e) => { e.preventDefault(); choose(i); },
    }, avatar(r.name || r.email, { square: r.type === 'org', size: 'sm' }),
    h('div', { class: 'row-main' }, h('div', { class: 't' }, r.name || r.email || 'Unnamed'),
      h('div', { class: 's' }, r.type === 'org' ? (r.domains || [])[0] || label(r.kind) : (r.org ? r.org.name : r.email || ''))))));
    list.hidden = !results.length;
    input.setAttribute('aria-expanded', String(!list.hidden));
  }
  function choose(i) {
    const r = items[i];
    if (!r) return;
    picked = { id: r.id, name: r.name || r.email, type: r.type };
    input.value = picked.name;
    list.hidden = true;
    if (onPick) onPick(picked, wrap);
  }
  input.addEventListener('input', () => {
    picked = null;
    clearTimeout(timer);
    const q = input.value.trim();
    if (!q) { show([]); return; }
    timer = setTimeout(async () => {
      const mine = ++seq;
      try {
        const res = await api('search', { q, record_type: recordType, limit: 8 });
        if (mine === seq) show(res.results.filter((r) => r.type === recordType));
      } catch { /* ignore */ }
    }, 140);
  });
  input.addEventListener('keydown', (e) => {
    if (list.hidden) return;
    if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
      e.preventDefault();
      active = (active + (e.key === 'ArrowDown' ? 1 : -1) + items.length) % items.length;
      $$('.palette-item', list).forEach((el, i) => el.setAttribute('aria-selected', String(i === active)));
    } else if (e.key === 'Enter') {
      e.preventDefault();
      choose(active);
    } else if (e.key === 'Escape') {
      e.stopPropagation();
      list.hidden = true;
    }
  });
  input.addEventListener('blur', () => setTimeout(() => { list.hidden = true; }, 120));
  wrap.value = () => picked;
  wrap.clear = () => { picked = null; input.value = ''; };
  return wrap;
}
