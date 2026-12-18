// The shell: boot, router, sidebar badges, the New menu and the ⌘K command palette.
import { $, $$, api, avatar, emptyState, h, icon, label, skeleton, state, toast } from './core.js';
import * as F from './forms.js';
import { network } from './network.js';
import * as V from './views.js';

const ROUTES = [
  [/^#\/(?:home)?$/, V.home, 'home'],
  [/^#\/companies$/, V.companies, 'companies'],
  [/^#\/people$/, V.people, 'people'],
  [/^#\/pipeline$/, V.pipeline, 'pipeline'],
  [/^#\/deals$/, V.deals, 'deals'],
  [/^#\/network(?:\/((?:org|person)-\d+))?$/, network, 'network'],
  [/^#\/review$/, V.review, 'review'],
  [/^#\/changes$/, V.changes, 'changes'],
  [/^#\/org\/(\d+)$/, V.org, 'companies'],
  [/^#\/person\/(\d+)$/, V.person, 'people'],
];

let seq = 0;
async function render({ keep = false } = {}) {
  const hash = location.hash || '#/home';
  let view = V.notFound;
  let args = [];
  let route = '';
  for (const [re, fn, r] of ROUTES) {
    const m = re.exec(hash);
    if (m) { view = fn; args = m.slice(1); route = r; break; }
  }
  const main = $('#main');
  const mine = ++seq;
  const scroll = main.scrollTop;
  const focusKey = keep && document.activeElement && document.activeElement.dataset ? document.activeElement.dataset.focusKey : null;
  if (!keep) { main.className = 'main'; main.replaceChildren(skeleton()); }
  $$('#nav a').forEach((a) => a.classList.toggle('active', a.dataset.route === route));
  try {
    const page = await view(...args);
    if (mine !== seq) return;
    main.className = 'main' + (page.flush ? ' flush' : '');
    main.replaceChildren(page.node);
    crumbs(page.crumbs || [page.title]);
    document.title = page.title + ' · ' + (state.brandTitle || 'CRM');
    if (keep) {
      main.scrollTop = scroll;
      const again = focusKey && main.querySelector(`[data-focus-key="${CSS.escape(focusKey)}"]`);
      if (again) again.focus({ preventScroll: true });
    } else {
      main.scrollTop = 0;
      main.focus({ preventScroll: true });
    }
  } catch (e) {
    if (mine !== seq) return;
    main.className = 'main';
    main.replaceChildren(h('div', { class: 'error-box', role: 'alert' }, e.message));
    crumbs(['Error']);
  }
}

function crumbs(parts) {
  const box = $('#crumbs');
  box.replaceChildren();
  parts.forEach((p, i) => {
    if (i) box.append(icon('chevron', 14));
    box.append(Array.isArray(p) ? h('a', { href: p[1] }, p[0]) : h('span', { class: 'here' }, p));
  });
}

async function loadBoot() {
  state.boot = await api('boot');
  const b = state.boot.badges;
  const due = $('#badge-due');
  due.textContent = String(b.due);
  due.hidden = !b.due;
  due.title = `${b.due} due for a touch`;
  const rev = $('#badge-review');
  rev.textContent = String(b.review);
  rev.hidden = !b.review;
}

// ---------- branding (crm.toml [ui]): name, mark or logo, colours, heading font ----------
// The server sends only #rrggbb colours, a font list, text and a mark of letters and digits.
const BRAND_KEYS = ['--accent', '--accent-hover', '--accent-soft', '--accent-ink', '--bg', '--panel', '--panel-2', '--line',
  '--line-2', '--text', '--muted', '--faint', '--gray-soft', '--font-head', '--brand-2'];
const mix = (a, pct, b) => `color-mix(in srgb, ${a} ${pct}%, ${b})`;
function brandVars(b, dark) {
  const v = {};
  if (b.heading_font) v['--font-head'] = b.heading_font;
  if (b.accent_2) v['--brand-2'] = b.accent_2;
  if (!dark) {
    const paper = b.paper || '#ffffff';
    if (b.accent) Object.assign(v, { '--accent': b.accent, '--accent-hover': mix(b.accent, 82, '#000'), '--accent-soft': mix(b.accent, 10, paper), '--accent-ink': b.accent });
    if (b.background) v['--bg'] = b.background;
    if (b.paper) Object.assign(v, { '--panel': b.paper, '--panel-2': mix(b.paper, 55, b.background || b.paper) });
    if (b.line) Object.assign(v, { '--line': b.line, '--line-2': mix(b.line, 50, paper) });
    if (b.ink) v['--text'] = b.ink;
    if (b.muted) Object.assign(v, { '--muted': b.muted, '--faint': mix(b.muted, 65, paper) });
    if (b.background && b.line) v['--gray-soft'] = mix(b.background, 65, b.line);
  } else {
    if (b.accent) Object.assign(v, { '--accent': mix(b.accent, 75, '#fff'), '--accent-hover': mix(b.accent, 62, '#fff'), '--accent-soft': mix(b.accent, 45, '#16171b'), '--accent-ink': mix(b.accent, 35, '#fff') });
    if (b.ink) Object.assign(v, { '--bg': mix(b.ink, 30, '#0e0f12'), '--panel': mix(b.ink, 22, '#17181c'), '--panel-2': mix(b.ink, 26, '#1b1c21') });
  }
  return v;
}
function favicon(b, dark) {
  let link = document.querySelector('link[rel="icon"]');
  if (!link) { link = h('link', { rel: 'icon' }); document.head.append(link); }
  if (b.logo) { link.href = '/brand/logo'; return; }
  const fill = /^#[0-9a-f]{6}$/i.test(b.accent || '') ? b.accent : (dark ? '#7c74ff' : '#4f46e5');
  const serif = /serif/i.test(b.heading_font || '') && !/sans-serif/i.test(b.heading_font || '');
  const mark = String(b.mark || 'C').replace(/[^\p{L}\p{N}]/gu, '').slice(0, 3) || 'C';
  const svg = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><rect width="32" height="32" rx="7" fill="${fill}"/>`
    + `<text x="16" y="22.5" font-size="${mark.length > 1 ? 13 : 19}" font-weight="700" text-anchor="middle" fill="#fff" `
    + `font-family="${serif ? 'Georgia, serif' : 'Helvetica, Arial, sans-serif'}">${mark}</text></svg>`;
  link.href = 'data:image/svg+xml,' + encodeURIComponent(svg);
}
function applyBrand(b) {
  if (!b) return;
  const name = $('#brand-name');
  const markEl = $('#brand-mark');
  name.replaceChildren(h('span', { class: 'brand-title' }, b.name));
  const crmInName = /\bCRM\b/i.test(b.name);
  if (!crmInName) name.append(h('span', { class: 'brand-sub' }, 'CRM'));
  state.brandTitle = crmInName ? b.name : b.name + ' CRM';
  if (b.logo) {
    markEl.classList.add('has-logo');
    markEl.replaceChildren(h('img', { src: '/brand/logo', alt: '' }));
  } else {
    markEl.textContent = b.mark || 'C';
  }
  const root = document.documentElement;
  if (b.heading_font) root.classList.add('brand-font');
  const dark = matchMedia('(prefers-color-scheme: dark)');
  const paint = () => {
    for (const k of BRAND_KEYS) root.style.removeProperty(k);
    for (const [k, v] of Object.entries(brandVars(b, dark.matches))) root.style.setProperty(k, v);
    favicon(b, dark.matches);
  };
  paint();
  dark.addEventListener('change', paint);
}

state.refresh = async () => { await Promise.all([render({ keep: true }), loadBoot().catch(() => {})]); };

// ---------- New menu ----------
const NEW = { touch: () => F.logTouch(), company: F.newCompany, person: () => F.newPerson(), opportunity: () => F.newOpportunity() };
function setupNewMenu() {
  const btnEl = $('#new-btn');
  const menu = $('#new-menu');
  btnEl.prepend(icon('plus', 14));
  const close = () => { menu.hidden = true; btnEl.setAttribute('aria-expanded', 'false'); };
  btnEl.addEventListener('click', () => {
    menu.hidden = !menu.hidden;
    btnEl.setAttribute('aria-expanded', String(!menu.hidden));
    if (!menu.hidden) menu.querySelector('button').focus();
  });
  menu.addEventListener('click', (e) => {
    const b = e.target.closest('[data-new]');
    if (!b) return;
    close();
    NEW[b.dataset.new]();
  });
  menu.addEventListener('keydown', (e) => {
    const items = $$('button', menu);
    const i = items.indexOf(document.activeElement);
    if (e.key === 'ArrowDown') { e.preventDefault(); items[(i + 1) % items.length].focus(); }
    if (e.key === 'ArrowUp') { e.preventDefault(); items[(i - 1 + items.length) % items.length].focus(); }
    if (e.key === 'Escape') { close(); btnEl.focus(); }
  });
  document.addEventListener('click', (e) => { if (!e.target.closest('.menu-wrap')) close(); });
}

// ---------- ⌘K palette ----------
const COMMANDS = [
  { t: 'Today', s: 'Go to', icon: 'home', run: () => { location.hash = '#/home'; } },
  { t: 'Companies', s: 'Go to', icon: 'building', run: () => { location.hash = '#/companies'; } },
  { t: 'People', s: 'Go to', icon: 'user', run: () => { location.hash = '#/people'; } },
  { t: 'Pipeline', s: 'Go to', icon: 'kanban', run: () => { location.hash = '#/pipeline'; } },
  { t: 'Opportunities', s: 'Go to', icon: 'dollar', run: () => { location.hash = '#/deals'; } },
  { t: 'Network', s: 'Go to', icon: 'network', run: () => { location.hash = '#/network'; } },
  { t: 'Review queue', s: 'Go to', icon: 'merge', run: () => { location.hash = '#/review'; } },
  { t: 'Changes', s: 'Go to', icon: 'history', run: () => { location.hash = '#/changes'; } },
  { t: 'Log a touch', s: 'Action', icon: 'call', run: () => F.logTouch() },
  { t: 'New company', s: 'Action', icon: 'plus', run: F.newCompany },
  { t: 'New person', s: 'Action', icon: 'plus', run: () => F.newPerson() },
  { t: 'New opportunity', s: 'Action', icon: 'plus', run: () => F.newOpportunity() },
];
let paletteOpen = false;
function openPalette() {
  if (paletteOpen) return;
  paletteOpen = true;
  const prev = document.activeElement;
  const input = h('input', { type: 'text', placeholder: 'Search companies and people, or type a command…', 'aria-label': 'Search', autocomplete: 'off' });
  const list = h('div', { class: 'palette-list', role: 'listbox' });
  const overlay = h('div', { class: 'overlay', onmousedown: (e) => { if (e.target === overlay) close(); } },
    h('div', { class: 'palette', role: 'dialog', 'aria-modal': 'true', 'aria-label': 'Search' },
      h('div', { class: 'palette-input' }, icon('search', 18), input, h('kbd', null, 'esc')), list));
  let items = [];
  let active = 0;
  let timer = null;
  let n = 0;
  function close() {
    paletteOpen = false;
    overlay.remove();
    if (prev && prev.focus) prev.focus();
  }
  function draw(records) {
    const q = input.value.trim().toLowerCase();
    const cmds = COMMANDS.filter((c) => !q || c.t.toLowerCase().includes(q));
    items = [...records.map((r) => ({
      t: r.name || r.email || 'Unnamed',
      s: r.type === 'org' ? [label(r.relationship && r.relationship.type), (r.domains || [])[0]].filter(Boolean).join(' · ') || label(r.kind)
        : [r.title, r.org && r.org.name].filter(Boolean).join(' · ') || r.email || '',
      av: { name: r.name || r.email, square: r.type === 'org' },
      run: () => { location.hash = (r.type === 'org' ? '#/org/' : '#/person/') + r.id; },
      section: r.type === 'org' ? 'Companies' : 'People',
    })), ...cmds.map((c) => ({ ...c, section: c.s === 'Action' ? 'Actions' : 'Go to' }))];
    active = Math.min(active, Math.max(0, items.length - 1));
    list.replaceChildren();
    let section = null;
    items.forEach((it, i) => {
      if (it.section !== section) { section = it.section; list.append(h('div', { class: 'palette-section' }, section)); }
      list.append(h('div', {
        class: 'palette-item', role: 'option', 'aria-selected': String(i === active),
        onmousemove: () => { if (active !== i) { active = i; mark(); } },
        onclick: () => { close(); it.run(); },
      }, it.av ? avatar(it.av.name, { square: it.av.square, size: 'sm' }) : h('span', { class: 'avatar sm av-7' }, icon(it.icon, 12)),
      h('div', { class: 'row-main' }, h('div', { class: 't' }, it.t), it.s ? h('div', { class: 's' }, it.s) : null)));
    });
    if (!items.length) list.append(emptyState('No matches'));
  }
  function mark() {
    $$('.palette-item', list).forEach((el, i) => {
      el.setAttribute('aria-selected', String(i === active));
      if (i === active) el.scrollIntoView({ block: 'nearest' });
    });
  }
  input.addEventListener('input', () => {
    active = 0;
    clearTimeout(timer);
    const q = input.value.trim();
    if (!q) { draw([]); return; }
    draw([]);
    timer = setTimeout(async () => {
      const mine = ++n;
      try {
        const res = await api('search', { q, limit: 6 });
        if (mine === n && paletteOpen) draw(res.results);
      } catch (e) { toast(e.message, null, true); }
    }, 120);
  });
  input.addEventListener('keydown', (e) => {
    if (e.key === 'ArrowDown') { e.preventDefault(); active = Math.min(items.length - 1, active + 1); mark(); }
    else if (e.key === 'ArrowUp') { e.preventDefault(); active = Math.max(0, active - 1); mark(); }
    else if (e.key === 'Enter') { e.preventDefault(); const it = items[active]; if (it) { close(); it.run(); } }
    else if (e.key === 'Escape') { e.preventDefault(); close(); }
  });
  document.body.append(overlay);
  draw([]);
  input.focus();
}

function typing(el) {
  return el && (el.tagName === 'INPUT' || el.tagName === 'TEXTAREA' || el.tagName === 'SELECT' || el.isContentEditable);
}

async function start() {
  $$('#nav a').forEach((a) => {
    const text = [...a.childNodes].filter((n) => n.nodeType === 3).map((n) => n.textContent).join('').trim();
    [...a.childNodes].filter((n) => n.nodeType === 3).forEach((n) => n.remove());
    a.prepend(icon(a.dataset.icon, 17), h('span', { class: 'lbl' }, text));
    a.title = text;
  });
  $('#open-palette').prepend(icon('search', 15));
  $('#open-palette').addEventListener('click', openPalette);
  setupNewMenu();
  document.addEventListener('keydown', (e) => {
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') { e.preventDefault(); openPalette(); }
    else if (e.key === '/' && !typing(e.target) && !document.querySelector('.overlay')) { e.preventDefault(); openPalette(); }
  });
  try {
    await loadBoot();
  } catch (e) {
    $('#main').replaceChildren(h('div', { class: 'error-box', role: 'alert' }, e.status === 401
      ? 'This tab is not signed in. Open the link that crm ui printed.' : e.message));
    return;
  }
  applyBrand(state.boot.brand);
  const who = state.boot.caller;
  $('#whoami').replaceChildren(avatar(who, { size: 'sm' }), h('span', null, who, state.boot.human ? '' : ' (agent view)'));
  window.addEventListener('hashchange', () => render());
  render();
}

start();
