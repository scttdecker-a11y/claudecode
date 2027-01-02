// The pages. Each view is async, fetches what it shows, and returns { title, crumbs, node, flush }.
import {
  $$, act, addDays, ago, api, avatar, card, daysBetween, dot, dueText, emptyState, fmtDate, fmtLong, fmtMonth, fmtTime, h,
  icon, label, money, orgLink, personLink, pill, plural, select, shortAgo, state, tier, toast, today,
} from './core.js';
import * as F from './forms.js';

const E = () => state.boot.enums;
const ORG_TYPES = () => E().rel_types.filter((t) => !E().person_rel_types.includes(t));
const STAGE_ORDER = () => Object.fromEntries(E().stages.map((s, i) => [s, i]));
const TIER_ORDER = { A: 0, B: 1, C: 2, Pass: 3 };
const stop = (e) => e.stopPropagation();

export function pageHead(title, sub, ...actions) {
  return h('div', { class: 'page-head' },
    h('div', null, h('h1', null, title), sub ? h('div', { class: 'sub' }, sub) : null),
    actions.length ? h('div', { class: 'record-actions' }, actions) : null);
}
export function btn(text, onclick, { primary = false, small = false, iconName = null, ghost = false, title = null } = {}) {
  return h('button', { type: 'button', title, class: `btn${primary ? ' btn-primary' : ''}${small ? ' btn-sm' : ''}${ghost ? ' btn-ghost' : ''}`, onclick },
    iconName ? icon(iconName, 14) : null, text);
}
function lastTouchCell(row) {
  return h('span', { class: 'nowrap', title: row.last_touch ? fmtDate(row.last_touch) : 'No touch recorded' },
    dot(row.recency), ' ', row.last_touch ? ago(row.last_touch) : h('span', { class: 'faint' }, 'Never'));
}
function cadenceCell(row) {
  return dueText(row) || (row.cadence_days ? h('span', { class: 'faint nowrap' }, `every ${row.cadence_days}d`) : '');
}
function stepCell(row) {
  if (!row.next_step) return '';
  const late = row.next_step_due && row.next_step_due < today();
  return h('span', { class: 'ellipsis', title: row.next_step },
    row.next_step_past ? h('span', { class: 'due' }, 'Past: ') : null, row.next_step, row.next_step_due ? h('span', { class: late ? 'due' : 'faint' }, ' · ' + fmtDate(row.next_step_due, true)) : null);
}

// ---------- a sortable, filterable table ----------
export function dataTable({ cols, st, rows, href, onRow, rowKey, emptyText }) {
  const wrap = h('div', { class: 'table-wrap' });
  function draw() {
    const col = cols.find((c) => c.key === st.sort) || cols[0];
    const sorted = [...rows].sort((a, b) => {
      const x = col.sort(a), y = col.sort(b);
      return (x < y ? -1 : x > y ? 1 : 0) * st.dir || String(a.name || '').localeCompare(String(b.name || ''));
    });
    const thead = h('thead', null, h('tr', null, cols.map((c) => h('th', {
      class: c.num ? 'num' : null, 'aria-sort': c.key === st.sort ? (st.dir > 0 ? 'ascending' : 'descending') : null,
    }, h('button', { type: 'button', onclick: () => {
      st.dir = st.sort === c.key ? -st.dir : 1;
      st.sort = c.key;
      draw();
    } }, c.label, c.key === st.sort ? (st.dir > 0 ? ' ↑' : ' ↓') : null)))));
    const shown = sorted.slice(0, st.limit);
    const go = (r) => { if (onRow) onRow(r); else location.hash = href(r); };
    const tbody = h('tbody', null, shown.map((r) => h('tr', {
      tabindex: '0', dataset: rowKey ? { key: rowKey(r) } : null, onclick: () => go(r),
      onkeydown: (e) => { if (e.key === 'Enter') go(r); },
    }, cols.map((c) => h('td', { class: c.num ? 'num' : null }, c.cell(r))))));
    const parts = [h('table', { class: 'grid' }, thead, tbody)];
    if (!rows.length) parts.push(emptyState('Nothing matches', emptyText));
    if (sorted.length > shown.length) {
      parts.push(h('div', { class: 'table-foot' }, btn(`Show ${Math.min(300, sorted.length - shown.length)} more`, () => {
        st.limit += 300;
        draw();
      }, { small: true })));
    }
    wrap.replaceChildren(...parts);
  }
  draw();
  return wrap;
}
function nameCell(name, sub, square) {
  return h('div', { class: 'cell-name' }, avatar(name, { square }),
    h('div', { class: 'row-main' }, h('div', { class: 'nm' }, name || 'Unnamed'), sub ? h('div', { class: 'sb' }, sub) : null));
}
export function filterSelect(st, key, options, allText, onchange) {
  return select([['', allText], ...options.map((o) => (Array.isArray(o) ? o : [o, label(o)]))], st[key], {
    class: 'select select-sm', 'aria-label': allText, onchange: (e) => { st[key] = e.target.value; onchange(); },
  });
}
export function searchBox(st, placeholder, onchange) {
  return h('input', { class: 'input input-sm', type: 'search', placeholder, value: st.q, 'aria-label': placeholder,
    oninput: (e) => { st.q = e.target.value; onchange(); } });
}

// ---------- Today ----------
export async function home() {
  const d = await api('home');
  const due = d.due;
  const opp = d.pipeline.opportunities;
  const steps = [...due.next_steps_due.map((s) => ({ ...s, late: true })), ...due.next_steps_upcoming];
  const kpi = (lbl, iconName, value, sub, onclick) => h(onclick ? 'a' : 'div', {
    class: 'card kpi', href: onclick ? '#' : null,
    onclick: onclick ? (e) => { e.preventDefault(); onclick(); } : null,
  }, h('div', { class: 'kpi-label' }, icon(iconName, 14), lbl), h('div', { class: 'kpi-value' }, value), h('div', { class: 'kpi-sub' }, sub));

  const kpis = h('div', { class: 'kpis' },
    kpi('Due for a touch', 'clock', due.total_due, 'past their cadence', () => { companyState.dueOnly = true; location.hash = '#/companies'; }),
    kpi('Next steps', 'flag', due.next_steps_due.length, `due now · ${due.next_steps_upcoming.length} more this week`),
    kpi('Open opportunities', 'dollar', opp.open, money(opp.open_value || 0) + ' open value', () => { location.hash = '#/deals'; }),
    kpi('To review', 'merge', d.review_open, 'possible duplicates', () => { location.hash = '#/review'; }));

  // Due list, grouped by relationship type (sponsors first, as the CRM orders them).
  const dueBody = h('div');
  if (!due.groups.length) dueBody.append(emptyState('All caught up', 'Nobody is past their touch cadence.'));
  for (const g of due.groups) {
    const items = [...g.orgs.map((o) => ({ ...o, kind: 'org' })), ...g.people.map((p) => ({ ...p, kind: 'person' }))];
    const list = h('div');
    const drawItems = (n) => {
      list.replaceChildren(...items.slice(0, n).map(dueItem));
      if (items.length > n) list.append(h('div', { class: 'list-more' }, btn(`Show ${items.length - n} more`, () => drawItems(items.length), { small: true, ghost: true })));
    };
    drawItems(5);
    dueBody.append(h('div', { class: 'group-title' }, pill(g.type), h('span', null, `${g.count} due`)), list);
  }
  if (due.put_off.length) {
    dueBody.append(h('div', { class: 'group-title' }, h('span', null, `${due.put_off.length} put off`)), ...due.put_off.map(putOffItem));
  }

  const past = due.next_steps_past;
  const stepsBody = steps.length || past.length ? h('div', null, steps.slice(0, 12).map(stepItem),
    past.length ? h('div', { class: 'group-title' }, h('span', null, `${past.length} already past: confirm or clear`)) : null,
    past.slice(0, 12).map(pastItem)) : emptyState('No next steps', 'Set one on any relationship.');
  const upcoming = d.activity.upcoming;
  const upcomingBody = upcoming.length ? h('div', null, upcoming.slice(0, 8).map((ev) => h('div', { class: 'row-item' },
    dateChip(ev.date, true), h('div', { class: 'row-main' },
      h('div', { class: 'row-title' }, h('span', { class: 'ellipsis' }, ev.subject || 'Meeting')),
      h('div', { class: 'who' }, whoLinks(ev), fmtTime(ev.at) ? ' · ' + fmtTime(ev.at) : ''))))) : emptyState('Nothing booked', 'Meetings in the next two weeks show here.');
  const recent = d.activity.recent;
  const recentBody = recent.length ? h('div', { class: 'timeline' }, recent.slice(0, 14).map((ev) => eventRow(ev, { showWho: true }))) : emptyState('No activity yet');

  const node = h('div', null,
    pageHead('Today', fmtLong(today())),
    kpis,
    h('div', { class: 'home-grid' },
      h('div', null, card('Due for a touch', dueBody, { count: due.total_due })),
      h('div', null, card('Next steps', stepsBody, { count: steps.length + past.length }), card('Coming up', upcomingBody),
        card('Recent activity', recentBody))));
  return { title: 'Today', node };
}

// Opens a blank message in the owner's own mail app; the CRM sends and drafts nothing. The due list already
// leaves out people marked do not contact, and its emails are work addresses only.
function emailLink(p) {
  if (!p.name || !p.email) return null;
  return h('a', { class: 'mail-link', href: 'mailto:' + encodeURIComponent(p.email).replace('%40', '@'),
    title: 'Email ' + p.email, 'aria-label': 'Email ' + p.name }, icon('email', 14));
}

function dueItem(it) {
  const isOrg = it.kind === 'org';
  const link = isOrg ? orgLink({ id: it.org_id, name: it.name }) : personLink({ id: it.person_id, name: it.name || it.email });
  const since = it.days_since_last_touch == null ? h('span', { class: 'due never' }, 'Never touched')
    : h('span', { class: 'due' }, `${it.days_since_last_touch}d since last touch`);
  const meta = h('div', { class: 'row-meta' }, since, it.cadence_days ? h('span', null, `every ${it.cadence_days}d`) : null,
    it.last_touch_channel && it.last_touch_channel !== 'other' ? h('span', null, 'last: ' + label(it.last_touch_channel)) : null,
    !isOrg && it.org ? h('span', null, 'at ', orgLink(it.org)) : null);
  if (isOrg && it.people && it.people.length) {
    meta.append(h('span', { class: 'who' }, 'reach ', it.people.map((p, i) => [i ? ', ' : '', personLink(p), emailLink(p)])));
  }
  if (it.next_step) meta.append(h('span', null, icon('flag', 12), ' ', it.next_step));
  const logBtn = btn('Log touch', () => F.logTouch(isOrg
    ? { org: { id: it.org_id, name: it.name }, people: it.people || [] }
    : { person: { id: it.person_id, name: it.name || it.email }, org: null }), { small: true });
  const notNow = btn('Not now', () => F.putOff(isOrg ? { org_id: it.org_id } : { person_id: it.person_id }, it.name || it.email),
    { small: true, ghost: true, title: 'Put off until a later date' });
  return h('div', { class: 'row-item' }, avatar(it.name || it.email, { square: isOrg }),
    h('div', { class: 'row-main' }, h('div', { class: 'row-title' }, link, isOrg ? null : emailLink(it), tier(it.tier),
      it.conflict_flag ? h('span', { class: 'pill pill-conflict' }, 'Conflict') : null), meta),
    h('div', { class: 'row-side' }, notNow, logBtn));
}

function putOffItem(it) {
  const target = it.org_id ? { org_id: it.org_id } : { person_id: it.person_id };
  const name = it.name || it.email;
  return h('div', { class: 'row-item' }, avatar(name, { square: !!it.org_id }),
    h('div', { class: 'row-main' },
      h('div', { class: 'row-title' }, it.org_id ? orgLink({ id: it.org_id, name }) : personLink({ id: it.person_id, name }), tier(it.tier)),
      h('div', { class: 'row-meta' }, `until ${fmtDate(it.put_off_until, true)}`)),
    h('div', { class: 'row-side' }, btn('Bring back', () => act('crm_set_relationship', { ...target, clear: ['put_off_until'] }, `${name} is no longer put off`), { small: true, iconName: 'undo' })));
}

function dateChip(iso, future = false) {
  const d = new Date(iso + 'T00:00:00Z');
  return h('div', { class: 'date-chip' + (future ? ' future' : ''), title: fmtDate(iso) },
    h('div', { class: 'm' }, d.toLocaleString(undefined, { month: 'short', timeZone: 'UTC' })),
    h('div', { class: 'd' }, String(d.getUTCDate())));
}

function stepItem(s) {
  const target = s.org_id ? { org_id: s.org_id } : { person_id: s.person_id };
  const link = s.org_id ? orgLink({ id: s.org_id, name: s.name }) : personLink({ id: s.person_id, name: s.name || s.email });
  return h('div', { class: 'row-item' }, dateChip(s.next_step_due, !s.late),
    h('div', { class: 'row-main' }, h('div', { class: 'row-title' }, h('span', { class: 'ellipsis', title: s.next_step }, s.next_step)),
      h('div', { class: 'who' }, link, s.late ? h('span', { class: 'due' }, ' · ', s.next_step_due < today() ? 'overdue' : 'today') : null)),
    h('div', { class: 'row-side' }, btn('Done', () => act('crm_set_relationship', { ...target, clear: ['next_step', 'next_step_due'] }, 'Next step done'), { small: true, iconName: 'check' })));
}

// A step whose text names only dates that have passed; it has no due date to show.
function pastItem(s) {
  const target = s.org_id ? { org_id: s.org_id } : { person_id: s.person_id };
  const link = s.org_id ? orgLink({ id: s.org_id, name: s.name }) : personLink({ id: s.person_id, name: s.name || s.email });
  return h('div', { class: 'row-item' },
    h('div', { class: 'row-main' }, h('div', { class: 'row-title' }, h('span', { class: 'ellipsis', title: s.next_step }, s.next_step)),
      h('div', { class: 'who' }, link)),
    h('div', { class: 'row-side' }, btn('Clear', () => act('crm_set_relationship', { ...target, clear: ['next_step'] }, 'Next step cleared'), { small: true, iconName: 'check' })));
}

function whoLinks(ev) {
  const parts = [];
  (ev.orgs || []).forEach((o) => parts.push(orgLink(o)));
  (ev.people || []).slice(0, 3).forEach((p) => parts.push(personLink(p)));
  if ((ev.people || []).length > 3) parts.push(`+${ev.people.length - 3}`);
  return parts.flatMap((p, i) => (i ? [', ', p] : [p]));
}

const SOURCE_LABEL = { gmail: 'Gmail', mail: 'Mail', calendar: 'Calendar', fireflies: 'Fireflies', manual: 'Logged', messages: 'Messages',
  quickbooks: 'QuickBooks', openclaw: 'OpenClaw', dashboard: 'Dashboard', drafts: 'Drafts', network_map: 'Map' };
function eventTitle(ev) {
  if (ev.subject) return ev.subject;
  if (ev.channel === 'email') return ev.direction === 'in' ? 'Email from them' : ev.direction === 'out' ? 'Email sent' : 'Email';
  return ev.channel === 'other' ? 'Touch' : label(ev.channel);
}
function eventRow(ev, { showWho = false, showOrg = false } = {}) {
  const meta = h('div', { class: 'event-meta' });
  const bits = [];
  if (showWho) bits.push(...whoLinks(ev));
  else if (ev.people && ev.people.length) bits.push(...ev.people.slice(0, 4).flatMap((p, i) => (i ? [', ', personLink(p)] : [personLink(p)])));
  if (showOrg && ev.org) bits.push(orgLink(ev.org));
  if (bits.length) meta.append(h('span', null, bits));
  const when = (ev.date || (ev.at || '').slice(0, 10));
  meta.append(h('span', { class: 'faint', title: fmtDate(when) }, (bits.length ? '· ' : '') + (showWho ? ago(when) : fmtDate(when, true)) + (fmtTime(ev.at) ? ' ' + fmtTime(ev.at) : '')));
  const src = SOURCE_LABEL[ev.source] || label(ev.source);
  if (src) meta.append(h('span', { class: 'faint' }, '· ' + src));
  return h('div', { class: 'event' },
    h('div', { class: 'event-icon ' + ev.channel, title: label(ev.channel) }, icon(ev.channel, 15)),
    h('div', { class: 'event-body' }, h('div', { class: 'event-title' }, eventTitle(ev)), meta));
}

// ---------- Companies ----------
export const companyState = { q: '', type: '', tier: '', stage: '', category: '', target: '', segment: '', dueOnly: false, sort: 'name', dir: 1, limit: 300 };
const TARGET_TAG = 'target: '; // a tag 'target: <list>' puts a company on that target list
const CHECK_TAG = 'conflict-check'; // look for an overlap before reaching out
const targetLists = (r) => (r.tags || []).filter((t) => t.startsWith(TARGET_TAG)).map((t) => t.slice(TARGET_TAG.length));
export async function companies() {
  const { rows } = await api('orgs');
  const st = companyState;
  const so = STAGE_ORDER();
  const cols = [
    { key: 'name', label: 'Company', cell: (r) => nameCell(r.name, r.domain || label(r.kind), true), sort: (r) => (r.name || '').toLowerCase() },
    { key: 'type', label: 'Relationship', cell: (r) => h('span', { class: 'chips' }, pill(r.type), r.conflict ? h('span', { class: 'pill pill-conflict' }, 'Conflict') : null,
      (r.tags || []).includes(CHECK_TAG) ? h('span', { class: 'pill', title: 'Possible overlap: see the notes before reaching out' }, 'Check first') : null), sort: (r) => r.type || '~' },
    { key: 'tier', label: 'Tier', cell: (r) => tier(r.tier), sort: (r) => TIER_ORDER[r.tier] ?? 9 },
    { key: 'stage', label: 'Stage', cell: (r) => label(r.stage), sort: (r) => so[r.stage] ?? 99 },
    { key: 'last', label: 'Last touch', cell: lastTouchCell, sort: (r) => r.days_since ?? 1e9 },
    { key: 'due', label: 'Cadence', cell: cadenceCell, sort: (r) => (r.due ? -(r.overdue_by_days ?? 1e6) : r.cadence_days ? 0 : 1) },
    { key: 'step', label: 'Next step', cell: stepCell, sort: (r) => r.next_step_due || (r.next_step ? '9998' : '9999') },
    { key: 'people', label: 'People', num: true, cell: (r) => r.people || '', sort: (r) => -r.people },
    { key: 'group', label: 'Group', cell: (r) => h('span', { class: 'muted' }, r.category_label || ''), sort: (r) => r.category_label || '~' },
  ];
  const types = [...new Set(rows.map((r) => r.type).filter(Boolean))];
  const groups = [...new Set(rows.map((r) => r.category_label).filter(Boolean))].sort();
  const targets = [...new Set(rows.flatMap(targetLists))].sort();
  const segments = [...new Set(rows.map((r) => r.segment).filter(Boolean))].sort();
  const holder = h('div');
  const count = h('span', { class: 'count' });
  function draw() {
    const q = st.q.trim().toLowerCase();
    const shown = rows.filter((r) => (!q || [r.name, r.domain, r.segment, r.hq, ...(r.tags || [])].some((v) => (v || '').toLowerCase().includes(q)))
      && (!st.type || (st.type === '-' ? !r.type : r.type === st.type)) && (!st.tier || r.tier === st.tier)
      && (!st.stage || r.stage === st.stage) && (!st.category || r.category_label === st.category)
      && (!st.target || targetLists(r).includes(st.target)) && (!st.segment || r.segment === st.segment) && (!st.dueOnly || r.due));
    count.textContent = `${shown.length} of ${plural(rows.length, 'company', 'companies')}`;
    holder.replaceChildren(dataTable({ cols, st, rows: shown, href: (r) => '#/org/' + r.id, emptyText: 'Try clearing a filter.' }));
  }
  const dueToggle = h('label', { class: 'check' }, h('input', { type: 'checkbox', checked: st.dueOnly, onchange: (e) => { st.dueOnly = e.target.checked; draw(); } }), 'Due only');
  const toolbar = h('div', { class: 'toolbar' },
    searchBox(st, 'Filter companies', draw),
    targets.length ? filterSelect(st, 'target', targets.map((t) => [t, t]), 'All target lists', draw) : null,
    segments.length ? filterSelect(st, 'segment', segments.map((g) => [g, g]), 'Any segment', draw) : null,
    filterSelect(st, 'type', [...ORG_TYPES().filter((t) => types.includes(t)), ['-', 'Not tracked']], 'All relationships', draw),
    filterSelect(st, 'tier', E().tiers.map((t) => [t, 'Tier ' + t]), 'Any tier', draw),
    filterSelect(st, 'stage', E().stages, 'Any stage', draw),
    groups.length ? filterSelect(st, 'category', groups.map((g) => [g, g]), 'Any group', draw) : null,
    dueToggle, h('span', { class: 'spacer' }), count);
  draw();
  return { title: 'Companies', node: h('div', null, pageHead('Companies', null, btn('New company', F.newCompany, { primary: true, iconName: 'plus' })), toolbar, holder) };
}

// ---------- People ----------
export const peopleState = { q: '', type: '', recency: '', dueOnly: false, sort: 'name', dir: 1, limit: 300 };
export async function people() {
  const { rows } = await api('people');
  const st = peopleState;
  const cols = [
    { key: 'name', label: 'Name', cell: (r) => nameCell(r.name || r.email, r.title || r.role || (r.name ? r.email : ''), false), sort: (r) => (r.name || '~' + (r.email || '')).toLowerCase() },
    { key: 'org', label: 'Company', cell: (r) => (r.org ? h('a', { href: '#/org/' + r.org_id, class: 'name-link', onclick: stop }, r.org) : ''), sort: (r) => (r.org || '~').toLowerCase() },
    { key: 'type', label: 'Relationship', cell: (r) => h('span', { class: 'chips' }, pill(r.type), r.do_not_contact ? h('span', { class: 'pill pill-dnc' }, 'Do not contact') : null), sort: (r) => r.type || '~' },
    { key: 'last', label: 'Last touch', cell: lastTouchCell, sort: (r) => r.days_since ?? 1e9 },
    { key: 'due', label: 'Cadence', cell: cadenceCell, sort: (r) => (r.due ? -(r.overdue_by_days ?? 1e6) : r.cadence_days ? 0 : 1) },
    { key: 'email', label: 'Email', cell: (r) => h('span', { class: 'muted' }, r.email || ''), sort: (r) => r.email || '~' },
  ];
  const types = [...new Set(rows.map((r) => r.type).filter(Boolean))];
  const holder = h('div');
  const count = h('span', { class: 'count' });
  function draw() {
    const q = st.q.trim().toLowerCase();
    const shown = rows.filter((r) => (!q || [r.name, r.email, r.org, r.title, r.role].some((v) => (v || '').toLowerCase().includes(q)))
      && (!st.type || (st.type === '-' ? !r.type : r.type === st.type)) && (!st.recency || r.recency === st.recency) && (!st.dueOnly || r.due));
    count.textContent = `${shown.length} of ${plural(rows.length, 'person', 'people')}`;
    holder.replaceChildren(dataTable({ cols, st, rows: shown, href: (r) => '#/person/' + r.id, emptyText: 'Try clearing a filter.' }));
  }
  const toolbar = h('div', { class: 'toolbar' },
    searchBox(st, 'Filter people', draw),
    filterSelect(st, 'type', [...E().rel_types.filter((t) => types.includes(t)), ['-', 'No relationship']], 'All relationships', draw),
    filterSelect(st, 'recency', ['Active', 'Recent', 'Dormant', ['No contact found', 'No contact']], 'Any recency', draw),
    h('label', { class: 'check' }, h('input', { type: 'checkbox', checked: st.dueOnly, onchange: (e) => { st.dueOnly = e.target.checked; draw(); } }), 'Due only'),
    h('span', { class: 'spacer' }), count);
  draw();
  return { title: 'People', node: h('div', null, pageHead('People', null, btn('New person', () => F.newPerson(), { primary: true, iconName: 'plus' })), toolbar, holder) };
}

// ---------- record pages: shared parts ----------
function stagePath(stage, onPick) {
  const stages = E().stages;
  const at = stages.indexOf(stage);
  return h('div', { class: 'path', role: 'group', 'aria-label': 'Stage' }, stages.map((s, i) => h('button', {
    type: 'button', 'aria-pressed': String(s === stage),
    class: s === stage ? 'current' + (s === 'dormant' ? ' dormant' : '') : (at >= 0 && i < at && stage !== 'dormant' && s !== 'dormant' ? 'done' : ''),
    title: s === stage ? 'Current stage' : 'Move to ' + s,
    onclick: () => { if (s !== stage) onPick(s); },
  }, s)));
}

function relationshipCard(rel, target, types) {
  const save = (patch, msg) => act('crm_set_relationship', { ...target, ...patch }, msg);
  const fieldSave = (key, value, what) => (value === '' || value == null
    ? save({ clear: [key] }, `${what} cleared`) : save({ [key]: value }, `${what} updated`));
  if (!rel) {
    const type = select(types.map((t) => [t, label(t)]), types.includes('prospect') ? 'prospect' : types[0]);
    return card('Relationship', h('div', { class: 'stack' },
      h('div', { class: 'muted' }, 'Not tracked yet. Track it to set a cadence, stage and next steps.'),
      type, btn('Track relationship', () => save({ type: type.value }, 'Relationship tracked'), { primary: true })));
  }
  let status;
  if (rel.due) {
    status = rel.days_since_last_touch == null ? h('span', { class: 'due never' }, icon('clock', 13), 'Never touched')
      : h('span', { class: 'due' }, icon('clock', 13), `Due: ${rel.overdue_by_days}d past its ${rel.cadence_days}-day cadence`);
  } else if (rel.put_off) {
    status = h('span', { class: 'muted' }, 'Put off until ' + fmtDate(rel.put_off_until, true));
  } else if (rel.cadence_days && rel.days_since_last_touch != null) {
    status = h('span', { class: 'ok' }, icon('check', 13), ' On track · next touch by ' + fmtDate(addDays(today(), rel.cadence_days - rel.days_since_last_touch), true));
  } else {
    status = h('span', { class: 'muted' }, 'No cadence set');
  }
  const inp = (key, value, what, attrs = {}) => h('input', { class: 'input', value: value ?? '', dataset: { focusKey: 'rel-' + key }, ...attrs,
    onchange: (e) => fieldSave(key, attrs.type === 'number' ? (e.target.value === '' ? '' : Number(e.target.value)) : e.target.value.trim(), what) });
  const sel = (key, options, value, what, allowEmpty = true) => select([...(allowEmpty ? [['', '—']] : []), ...options], value,
    { dataset: { focusKey: 'rel-' + key }, onchange: (e) => fieldSave(key, e.target.value, what) });
  const props = h('div', { class: 'props' },
    h('div', { class: 'k' }, 'Type'), h('div', { class: 'v' }, sel('type', types.map((t) => [t, label(t)]), rel.type, 'Type', false)),
    h('div', { class: 'k' }, 'Tier'), h('div', { class: 'v' }, sel('tier', E().tiers.map((t) => [t, t]), rel.tier, 'Tier')),
    h('div', { class: 'k' }, 'Stage'), h('div', { class: 'v' }, sel('stage', E().stages.map((s) => [s, label(s)]), rel.stage, 'Stage')),
    h('div', { class: 'k' }, 'Cadence (days)'), h('div', { class: 'v' }, inp('cadence_days', rel.cadence_days, 'Cadence', { type: 'number', min: 1, placeholder: 'None' })),
    h('div', { class: 'k' }, 'Next step'), h('div', { class: 'v' }, inp('next_step', rel.next_step, 'Next step', { type: 'text', placeholder: 'Add a next step' })),
    h('div', { class: 'k' }, 'Due'), h('div', { class: 'v' }, inp('next_step_due', rel.next_step_due, 'Due date', { type: 'date' })),
    h('div', { class: 'k' }, 'Audience'), h('div', { class: 'v' }, sel('audience', E().audiences.map((a) => [a, label(a)]), rel.audience, 'Audience')),
    rel.owner !== undefined ? [h('div', { class: 'k' }, 'PE owner'), h('div', { class: 'v static' }, rel.owner ? orgLink(rel.owner) : h('span', { class: 'faint' }, '—'))] : null,
    rel.referred_by ? [h('div', { class: 'k' }, 'Referred by'), h('div', { class: 'v static' }, personLink(rel.referred_by))] : null,
    h('div', { class: 'k full' }, 'Notes'),
    h('div', { class: 'v full' }, h('textarea', { class: 'textarea', placeholder: 'Notes on the relationship', dataset: { focusKey: 'rel-notes' },
      onchange: (e) => fieldSave('notes', e.target.value.trim(), 'Notes') }, rel.notes || '')));
  return card('Relationship', h('div', null, h('div', { class: 'status-line' }, status), props));
}

function tagsEditor(tags, tool, target) {
  const box = h('div', { class: 'static' });
  (tags || []).forEach((t) => box.append(h('span', { class: 'tag' }, t, h('button', { type: 'button', 'aria-label': 'Remove ' + t,
    onclick: () => F.setTags(tool, target, tags.filter((x) => x !== t), `Tag ${t} removed`) }, '×'))));
  box.append(h('input', { class: 'input input-sm', type: 'text', placeholder: '+ tag', dataset: { focusKey: tool + '-tag' },
    onkeydown: (e) => { if (e.key === 'Enter' && e.target.value.trim()) { e.preventDefault(); act(tool, { ...target, tags: [e.target.value.trim()] }, 'Tag added'); } } }));
  return box;
}
function textProp(k, value, tool, target, key, attrs = {}) {
  return [h('div', { class: 'k' }, k), h('div', { class: 'v' }, h('input', {
    class: 'input', type: 'text', value: value ?? '', placeholder: '—', dataset: { focusKey: tool + '-' + key }, ...attrs,
    onchange: (e) => {
      const v = e.target.value.trim();
      act(tool, { ...target, ...(v ? { [key]: v } : { clear: [key] }) }, `${k} ${v ? 'updated' : 'cleared'}`);
    },
  }))];
}
function notesProp(value, tool, target) {
  return [h('div', { class: 'k full' }, 'Notes'), h('div', { class: 'v full' }, h('textarea', {
    class: 'textarea', placeholder: 'Notes', dataset: { focusKey: tool + '-notes' },
    onchange: (e) => { const v = e.target.value.trim(); act(tool, { ...target, ...(v ? { notes: v } : { clear: ['notes'] }) }, 'Notes saved'); },
  }, value || ''))];
}

function composer({ org = null, people = [], person = null }) {
  let channel = 'call';
  const seg = h('div', { class: 'seg', role: 'group', 'aria-label': 'Channel' });
  for (const c of ['call', 'meeting', 'email', 'text', 'other']) {
    seg.append(h('button', { type: 'button', 'aria-pressed': String(c === channel), onclick: (e) => {
      channel = c;
      $$('button', seg).forEach((b) => b.setAttribute('aria-pressed', String(b === e.currentTarget)));
    } }, icon(c, 14), label(c)));
  }
  const date = h('input', { class: 'input input-sm', type: 'date', value: today(), max: today(), 'aria-label': 'Date' });
  const subject = h('input', { class: 'input', type: 'text', maxlength: 300, placeholder: 'What was it about? A short label, never the content' });
  const chosen = new Set(person ? [person.id] : []);
  const chips = h('div', { class: 'chips' }, people.slice(0, 12).map((p) => h('button', {
    type: 'button', class: 'chip', 'aria-pressed': 'false',
    onclick: (e) => { if (chosen.has(p.id)) chosen.delete(p.id); else chosen.add(p.id); e.currentTarget.setAttribute('aria-pressed', String(chosen.has(p.id))); },
  }, avatar(p.name, { size: 'sm' }), p.name || 'Unnamed')));
  const save = h('button', { type: 'submit', class: 'btn btn-primary' }, 'Log touch');
  const form = h('form', { class: 'card composer' },
    h('div', { class: 'composer-row' }, seg, h('span', { class: 'spacer' }), date),
    subject,
    people.length ? h('div', { class: 'composer-row' }, h('span', { class: 'hint' }, 'With'), chips) : null,
    h('div', { class: 'composer-row' }, h('span', { class: 'hint' }, 'Logged by hand: for calls, meetings and texts the sync jobs cannot see.'),
      h('span', { class: 'spacer' }), save));
  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    save.disabled = true;
    const args = { channel, subject: subject.value.trim() || null, person_ids: [...chosen], direction: channel === 'email' ? 'out' : 'both' };
    if (org) args.org_id = org.id;
    if (date.value && date.value !== today()) args.at = date.value;
    try { await act('crm_log_touch', args, `${label(channel)} logged`); } catch { save.disabled = false; }
  });
  return form;
}

function quarters(counts) {
  const entries = Object.entries(counts || {}).reverse();
  if (!entries.some(([, n]) => n)) return null;
  const max = Math.max(1, ...entries.map(([, n]) => n));
  return h('div', { class: 'quarters', role: 'img', 'aria-label': 'Interactions by quarter: ' + entries.map(([q, n]) => `${q} ${n}`).join(', ') },
    entries.map(([q, n]) => {
      const bar = h('div', { class: 'bar' + (n ? ' on' : ''), title: `${n} in ${q}` });
      bar.style.height = Math.max(2, Math.round((n / max) * 34)) + 'px';
      return h('div', { class: 'quarter' }, h('span', { class: 'small muted' }, String(n)), bar, h('span', { class: 'lbl' }, q.replace('-', ' ')));
    }));
}

function timeline(touches, opts = {}) {
  if (!touches.length) return emptyState('No touches yet', 'Log the first one above.');
  const box = h('div', { class: 'timeline' });
  let month = null;
  for (const t of touches) {
    const day = (t.at || '').slice(0, 10);
    const m = day.slice(0, 7);
    if (m !== month) { month = m; box.append(h('div', { class: 'month' }, fmtMonth(day))); }
    box.append(eventRow({ ...t, date: day }, opts));
  }
  return box;
}

function tabs(defs) {
  const bar = h('div', { class: 'tabs', role: 'tablist' });
  const panel = h('div', { role: 'tabpanel' });
  const show = (i) => {
    $$('button', bar).forEach((b, j) => b.setAttribute('aria-selected', String(i === j)));
    panel.replaceChildren(defs[i].body());
    tabs.last = defs[i].key;
  };
  defs.forEach((d, i) => bar.append(h('button', { type: 'button', role: 'tab', onclick: () => show(i) }, d.label, d.n != null ? h('span', { class: 'n' }, d.n) : null)));
  const start = Math.max(0, defs.findIndex((d) => d.key === tabs.last));
  show(start);
  return h('div', null, bar, panel);
}

const RELATION = { works_there: 'Works there', used_to_work_there: 'Used to work there', colleague: 'Colleague',
  former_colleague: 'Former colleague', shared_meetings: 'Met together', shared_threads: 'On the same threads', referred_by: 'Referred them' };
function relationText(r) {
  if (RELATION[r.relation]) return RELATION[r.relation];
  if (r.relation.startsWith('linked_org:')) return 'At a linked firm (' + label(r.relation.slice(11)).toLowerCase() + ')';
  return label(r.relation);
}
function pathsCard(paths) {
  const list = (paths && paths.paths) || [];
  const body = list.length ? h('div', { class: 'side-list' }, list.map((p) => {
    const days = p.days_since_last_touch;
    const strength = days == null ? 0 : days <= 30 ? 3 : days <= 120 ? 2 : 1;
    return h('div', { class: 'side-item' }, avatar(p.via.name || p.email, { size: 'sm' }),
      h('div', { class: 'row-main' }, h('a', { class: 't name-link', href: '#/person/' + p.via.id }, p.via.name || p.email || 'Unnamed'),
        h('div', { class: 's' }, p.relations.map(relationText).join(' · '), p.org ? ' · ' + p.org.name : '')),
      h('span', { class: 'strength', title: days == null ? 'No touch recorded' : `Last touch ${ago(p.last_touch).toLowerCase()}` },
        [1, 2, 3].map((n) => h('i', { class: n <= strength ? 'on' : '' }))));
  })) : emptyState('No warm paths found', 'Colleagues, shared meetings and linked firms show here.');
  return card('Warm paths', body, { count: list.length || null });
}

function historyCard(history) {
  if (!history || !history.length) return null;
  return card('Stage history', h('div', null, history.map((s) => h('div', { class: 'history-item' },
    h('span', { class: 'faint nowrap' }, fmtDate((s.at || '').slice(0, 10), true)),
    h('span', null, s.from_stage ? label(s.from_stage) + ' → ' : 'Set to ', h('strong', null, label(s.to_stage) || 'none')),
    s.by ? h('span', { class: 'faint ellipsis' }, s.by) : null))));
}

function opportunitiesList(opps, org) {
  const box = h('div');
  box.append(h('div', { class: 'toolbar' }, h('span', { class: 'spacer' }), btn('New opportunity', () => F.newOpportunity({ org }), { small: true, iconName: 'plus' })));
  if (!opps.length) { box.append(emptyState('No opportunities', 'Open one when there is something to sell.')); return box; }
  for (const o of opps) {
    box.append(h('div', { class: 'opp-card' },
      h('div', { class: 'row-main' }, h('div', { class: 't' }, label(o.offer), o.value ? h('span', { class: 'muted' }, ' · ' + money(o.value)) : null),
        h('div', { class: 'row-meta' }, org ? null : orgLink(o.org), o.person ? personLink(o.person) : null, o.source ? label(o.source) : null,
          'opened ' + fmtDate(o.opened, true), o.closed ? 'closed ' + fmtDate(o.closed, true) : null)),
      select(E().opp_stages.map((s) => [s, label(s)]), o.stage, { class: 'select select-sm', 'aria-label': 'Stage', dataset: { focusKey: 'opp-' + o.id },
        onchange: (e) => act('crm_set_opportunity', { opportunity_id: o.id, stage: e.target.value }, `Moved to ${e.target.value}`) })));
  }
  return box;
}

const LINK_LABEL = { owns: ['Owns', 'Owned by'], placed_owner: ['Placed an owner at', 'Owner placed by'], co_invests: ['Co-invests with', 'Co-invests with'],
  invests: ['Invests in', 'Backed by'], board: ['Board seat at', 'Board seat held by'], customer: ['Customer of', 'Has as a customer'],
  partner: ['Partner of', 'Partner of'], service: ['Serves', 'Served by'], diligence: ['Diligence on', 'Diligence by'],
  deal_interest: ['Deal interest in', 'Deal interest from'], competes_with: ['Competes with', 'Competes with'], refers: ['Refers to', 'Referred by'],
  other: ['Linked to', 'Linked to'] };
function tiesList(d) {
  const items = [];
  for (const l of d.links || []) {
    const [outText, inText] = LINK_LABEL[l.kind] || ['Linked to', 'Linked to'];
    items.push(h('div', { class: 'side-item' }, icon('link', 15),
      h('div', { class: 'row-main' }, h('span', { class: 's' }, l.direction === 'out' ? outText : inText),
        l.org ? h('a', { class: 't name-link', href: '#/org/' + l.org.id }, l.org.name) : h('span', { class: 't' }, l.label || '—'),
        l.end_date ? h('span', { class: 's' }, 'ended ' + fmtDate(l.end_date, true)) : null)));
  }
  for (const p of d.portfolio || []) {
    items.push(h('div', { class: 'side-item' }, avatar(p.org.name, { square: true, size: 'sm' }),
      h('div', { class: 'row-main' }, h('span', { class: 's' }, 'Portfolio company'), h('a', { class: 't name-link', href: '#/org/' + p.org.id }, p.org.name)), pill(p.type)));
  }
  return items.length ? h('div', { class: 'side-list' }, items) : emptyState('No ties recorded', 'Owners, investors, partners and competitors show here.');
}

// ---------- company record ----------
export async function org(id) {
  const d = await api('org', { id: Number(id) });
  const o = d.org;
  const rel = d.relationship;
  const target = { org_id: o.id };
  const ref = { id: o.id, name: o.name };
  const domain = (o.domains || [])[0];
  const sub = h('div', { class: 'record-sub' });
  const subParts = [];
  if (domain && /^[a-z0-9.-]+\.[a-z]{2,}$/i.test(domain)) {
    subParts.push(h('a', { class: 'link', href: 'https://' + domain, target: '_blank', rel: 'noopener noreferrer' }, domain, ' ', icon('external', 12)));
  }
  subParts.push(label(o.kind));
  if (o.hq) subParts.push(o.hq);
  if (o.segment) subParts.push(o.segment);
  subParts.forEach((p, i) => { if (i) sub.append(h('span', { class: 'sep' }, '•')); sub.append(p); });
  const head = h('div', { class: 'record-head' }, avatar(o.name, { square: true, size: 'lg' }),
    h('div', { class: 'record-title' }, h('h1', null, o.name, ' ', rel ? pill(rel.type) : null, ' ', rel ? tier(rel.tier) : null), sub),
    h('div', { class: 'record-actions' },
      btn('Log touch', () => F.logTouch({ org: ref, people: d.people }), { iconName: 'call' }),
      btn('Opportunity', () => F.newOpportunity({ org: ref }), { iconName: 'plus' }),
      btn('Person', () => F.newPerson({ org: ref }), { iconName: 'plus' }),
      o.category ? btn('Map', () => { location.hash = '#/network/org-' + o.id; }, { iconName: 'network', title: 'Show on the network map' }) : null));
  const banner = o.conflict_flag ? h('div', { class: 'banner banner-bad' }, icon('alert'),
    h('div', null, h('strong', null, 'Conflict: no prospect outreach.'), ' ',
      [...(d.conflicts || []).map((c) => label(c.kind) + (c.against ? ` (${c.against.name})` : '') + (c.until ? ` until ${fmtDate(c.until, true)}` : '')), o.conflict_note].filter(Boolean).join('; '))) : null;
  const path = rel ? stagePath(rel.stage, (s) => act('crm_set_relationship', { ...target, stage: s }, `Stage: ${s}`)) : null;

  const details = card('Details', h('div', { class: 'props' },
    h('div', { class: 'k' }, 'Name'), h('div', { class: 'v' }, h('input', { class: 'input', value: o.name, dataset: { focusKey: 'org-name' },
      onchange: (e) => e.target.value.trim() && act('crm_upsert_org', { ...target, name: e.target.value.trim() }, 'Name updated') })),
    h('div', { class: 'k' }, 'Kind'), h('div', { class: 'v' }, select(E().org_kinds, o.kind, { dataset: { focusKey: 'org-kind' },
      onchange: (e) => act('crm_upsert_org', { ...target, kind: e.target.value }, 'Kind updated') })),
    h('div', { class: 'k' }, 'Domains'), h('div', { class: 'v static' }, (o.domains || []).map((dm) => h('span', { class: 'tag' }, dm)),
      h('input', { class: 'input input-sm', type: 'text', placeholder: '+ domain', dataset: { focusKey: 'org-domain' },
        onkeydown: async (e) => {
          if (e.key !== 'Enter' || !e.target.value.trim()) return;
          e.preventDefault();
          const res = await act('crm_upsert_org', { ...target, domains: [e.target.value.trim()] }, 'Domain added');
          (res.domain_conflicts || []).forEach(() => toast('That domain belongs to another company: merge them from the review queue or with an agent', null, true));
        } })),
    textProp('Website', o.website, 'crm_upsert_org', target, 'website'),
    textProp('Segment', o.segment, 'crm_upsert_org', target, 'segment'),
    textProp('HQ', o.hq, 'crm_upsert_org', target, 'hq'),
    h('div', { class: 'k' }, 'Tags'), h('div', { class: 'v' }, tagsEditor(o.tags, 'crm_upsert_org', target)),
    o.aliases && o.aliases.length ? [h('div', { class: 'k' }, 'Also known as'), h('div', { class: 'v static muted' }, o.aliases.join(', '))] : null,
    o.entity_name ? [h('div', { class: 'k' }, 'OpenClaw'), h('div', { class: 'v static' }, o.entity_name)] : null,
    h('div', { class: 'k' }, 'Sources'), h('div', { class: 'v static' }, (d.sources || []).map((s) => h('span', { class: 'pill' }, SOURCE_LABEL[s.source] || label(s.source)))),
    notesProp(o.notes, 'crm_upsert_org', target)));

  const people = d.people || [];
  const peopleBody = people.length ? h('div', { class: 'side-list' }, people.map((p) => h('div', { class: 'side-item' }, avatar(p.name || p.email, { size: 'sm' }),
    h('div', { class: 'row-main' }, h('a', { class: 't name-link', href: '#/person/' + p.id }, p.name || p.email || 'Unnamed'),
      h('div', { class: 's' }, [p.title || p.role, p.last_touch ? ago(p.last_touch) : 'never touched'].filter(Boolean).join(' · '))),
    p.do_not_contact ? h('span', { class: 'pill pill-dnc', title: 'Do not contact' }, icon('ban', 12)) : null))) : emptyState('No people yet');
  const former = (d.former_people || []).length ? h('details', null, h('summary', { class: 'small muted' }, plural(d.former_people.length, 'former person', 'former people')),
    h('div', { class: 'side-list' }, d.former_people.map((p) => h('div', { class: 'side-item' }, avatar(p.name, { size: 'sm' }),
      h('div', { class: 'row-main' }, h('a', { class: 't name-link', href: '#/person/' + p.id }, p.name || p.email), h('div', { class: 's' }, 'left ' + fmtDate(p.end_date, true))))))) : null;
  const conflicts = d.conflicts || [];
  const conflictsBody = h('div', null, conflicts.map((c) => h('div', { class: 'conflict-item' }, icon('alert', 15),
    h('div', { class: 'row-main' }, h('strong', null, label(c.kind)), c.against ? [' with ', orgLink(c.against)] : null,
      h('div', { class: 'small' }, `blocks ${c.blocks}`, c.until ? ` · until ${fmtDate(c.until, true)}` : '', c.note ? ` · ${c.note}` : '')),
    h('button', { type: 'button', class: 'btn btn-ghost btn-sm', 'aria-label': 'Remove conflict',
      onclick: () => act('crm_set_conflict', { ...target, kind: c.kind, against_org_id: c.against ? c.against.id : null, remove: true }, 'Conflict removed') }, icon('x', 13)))),
  (d.conflicts_against_it || []).map((c) => h('div', { class: 'small muted' }, 'Named in a conflict on ', orgLink(c.org), ` (${label(c.kind)})`)),
  conflicts.length ? null : h('div', { class: 'muted small' }, 'None.'));

  const center = h('div', null, tabs([
    { key: 'activity', label: 'Activity', n: (d.recent_touches || []).length, body: () => h('div', null,
      composer({ org: ref, people }), quarters(d.touch_counts_by_quarter), timeline(d.recent_touches || [])) },
    { key: 'opps', label: 'Opportunities', n: (d.opportunities || []).length, body: () => opportunitiesList(d.opportunities || [], ref) },
    { key: 'ties', label: 'Ties', n: (d.links || []).length + (d.portfolio || []).length, body: () => tiesList(d) },
  ]));
  const right = h('div', { class: 'col-right' },
    card('People', h('div', null, peopleBody, former), { count: people.length, action: btn('Add', () => F.newPerson({ org: ref }), { small: true, ghost: true, iconName: 'plus' }) }),
    pathsCard(d.paths),
    card('Conflicts', conflictsBody, { action: btn('Add', () => F.addConflict(ref), { small: true, ghost: true, iconName: 'plus' }) }),
    rel ? historyCard(rel.stage_history) : null);
  const node = h('div', null, head, banner, path, h('div', { class: 'record-grid' },
    h('div', null, relationshipCard(rel, target, ORG_TYPES()), details), center, right));
  return { title: o.name, crumbs: [['Companies', '#/companies'], o.name], node };
}

// ---------- person record ----------
export async function person(id) {
  const d = await api('person', { id: Number(id) });
  const p = d.person;
  const rel = d.relationship;
  const target = { person_id: p.id };
  const name = p.name || (p.emails[0] && p.emails[0].email) || 'Unnamed';
  const ref = { id: p.id, name };
  const current = (d.affiliations || []).filter((a) => !a.end_date);
  const main = current[0];
  const sub = h('div', { class: 'record-sub' });
  const subParts = [];
  if (p.title || main) subParts.push(h('span', null, p.title || (main && main.role) || '', p.title || (main && main.role) ? (main ? ' at ' : '') : '', main ? orgLink(main.org) : null));
  const work = (p.emails || []).find((e) => e.kind === 'work') || (p.emails || [])[0];
  if (work) subParts.push(h('a', { class: 'link', href: 'mailto:' + work.email }, work.email));
  if (p.linkedin && /^https:\/\/([a-z]+\.)?linkedin\.com\//i.test(p.linkedin)) subParts.push(h('a', { class: 'link', href: p.linkedin, target: '_blank', rel: 'noopener noreferrer' }, 'LinkedIn ', icon('external', 12)));
  subParts.forEach((x, i) => { if (i) sub.append(h('span', { class: 'sep' }, '•')); sub.append(x); });
  const head = h('div', { class: 'record-head' }, avatar(name, { size: 'lg' }),
    h('div', { class: 'record-title' }, h('h1', null, name, ' ', rel ? pill(rel.type) : null, ' ', rel ? tier(rel.tier) : null,
      p.do_not_contact ? [' ', h('span', { class: 'pill pill-dnc' }, icon('ban', 12), 'Do not contact')] : null), sub),
    h('div', { class: 'record-actions' }, btn('Log touch', () => F.logTouch({ person: ref }), { iconName: 'call' }),
      main ? btn('Opportunity', () => F.newOpportunity({ org: main.org }), { iconName: 'plus' }) : null,
      p.category ? btn('Map', () => { location.hash = '#/network/person-' + p.id; }, { iconName: 'network', title: 'Show on the network map' }) : null));
  const cc = d.can_contact || {};
  let banner = null;
  if (cc.allowed) {
    banner = h('div', { class: 'banner banner-ok' }, icon('check'), h('div', null, 'Agents may prepare an unrequested note to ', name, ' today.'));
  } else if (cc.reasons) {
    const hard = cc.reasons.some((r) => ['do_not_contact', 'never_draft', 'conflict', 'never_draft_boards_and_sponsors', 'never_draft_topic'].includes(r.rule));
    banner = h('div', { class: 'banner ' + (hard ? 'banner-bad' : 'banner-warn') }, icon(hard ? 'ban' : 'clock'),
      h('div', null, h('strong', null, 'Agents may not prepare a note'), cc.next_allowed ? ` until ${fmtDate(cc.next_allowed, true)}` : '', ':',
        h('ul', null, cc.reasons.map((r) => h('li', null, r.detail || label(r.rule))))));
  }
  const path = rel ? stagePath(rel.stage, (s) => act('crm_set_relationship', { ...target, stage: s }, `Stage: ${s}`)) : null;

  const details = card('Details', h('div', { class: 'props' },
    textProp('Name', p.name, 'crm_upsert_person', target, 'full_name'),
    textProp('Title', p.title, 'crm_upsert_person', target, 'title'),
    h('div', { class: 'k' }, 'Emails'), h('div', { class: 'v static' }, (p.emails || []).map((e) => h('span', { class: 'tag', title: e.kind }, e.email)),
      h('input', { class: 'input input-sm', type: 'email', placeholder: '+ email', dataset: { focusKey: 'person-email' },
        onkeydown: (e) => { if (e.key === 'Enter' && e.target.value.trim()) { e.preventDefault(); act('crm_upsert_person', { ...target, emails: [e.target.value.trim()] }, 'Email added'); } } })),
    h('div', { class: 'k' }, 'Phones'), h('div', { class: 'v static' }, (p.phones || []).map((ph) => h('span', { class: 'tag' }, ph)),
      h('input', { class: 'input input-sm', type: 'tel', placeholder: '+ phone', dataset: { focusKey: 'person-phone' },
        onkeydown: (e) => { if (e.key === 'Enter' && e.target.value.trim()) { e.preventDefault(); act('crm_upsert_person', { ...target, phones: [e.target.value.trim()] }, 'Phone added'); } } })),
    textProp('LinkedIn', p.linkedin, 'crm_upsert_person', target, 'linkedin'),
    h('div', { class: 'k' }, 'Tags'), h('div', { class: 'v' }, tagsEditor(p.tags, 'crm_upsert_person', target)),
    h('div', { class: 'k' }, 'Do not contact'), h('div', { class: 'v static' }, h('label', { class: 'check' },
      h('input', { type: 'checkbox', checked: p.do_not_contact, dataset: { focusKey: 'person-dnc' },
        onchange: (e) => act('crm_upsert_person', { ...target, do_not_contact: e.target.checked }, e.target.checked ? 'Marked do not contact' : 'Do not contact lifted') }),
      p.do_not_contact ? 'Yes: no outreach' : 'No')),
    h('div', { class: 'k' }, 'Sources'), h('div', { class: 'v static' }, (d.sources || []).map((s) => h('span', { class: 'pill' }, SOURCE_LABEL[s.source] || label(s.source)))),
    notesProp(p.notes, 'crm_upsert_person', target)));

  const notes = d.recent_notes || [];
  const notesBody = () => (notes.length ? h('div', { class: 'side-list' }, notes.map((n) => h('div', { class: 'side-item' }, icon('email', 15),
    h('div', { class: 'row-main' }, h('span', { class: 't' }, n.subject || '(no subject)'),
      h('div', { class: 's' }, [label(n.status), n.agent, n.format ? label(n.format) : null, fmtDate((n.prepared_at || '').slice(0, 10), true)].filter(Boolean).join(' · ')))))) : emptyState('No notes prepared', 'Notes agents draft for this person show here.'));
  const center = h('div', null, tabs([
    { key: 'activity', label: 'Activity', n: (d.recent_touches || []).length, body: () => h('div', null,
      composer({ person: ref }), quarters(d.touch_counts_by_quarter), timeline(d.recent_touches || [], { showOrg: true })) },
    { key: 'notes', label: 'Notes prepared', n: notes.length, body: notesBody },
    { key: 'opps', label: 'Opportunities', n: (d.opportunities || []).length, body: () => opportunitiesList(d.opportunities || [], null) },
  ]));
  const affBody = (d.affiliations || []).length ? h('div', { class: 'side-list' }, d.affiliations.map((a) => h('div', { class: 'side-item' },
    avatar(a.org ? a.org.name : '?', { square: true, size: 'sm' }),
    h('div', { class: 'row-main' }, a.org ? h('a', { class: 't name-link', href: '#/org/' + a.org.id }, a.org.name) : h('span', { class: 't' }, '—'),
      h('div', { class: 's' }, [a.role, a.is_primary && !a.end_date ? 'main' : null, a.end_date ? 'left ' + fmtDate(a.end_date, true) : null].filter(Boolean).join(' · '))),
    !a.end_date && a.org ? btn('Left', () => act('crm_upsert_person', { ...target, org_id: a.org.id, end_date: today() }, `Marked as left ${a.org.name}`), { small: true, ghost: true, title: 'Mark as left today' }) : null))) : emptyState('No companies');
  const referred = (d.referred || []).length ? card('Referred', h('div', { class: 'side-list' }, d.referred.map((r) => h('div', { class: 'side-item' },
    h('div', { class: 'row-main' }, r.org ? orgLink(r.org, 't name-link') : personLink(r.person, 't name-link'), h('div', { class: 's' }, label(r.type))))))) : null;
  const reviews = (d.open_reviews || []).length ? card('Possible duplicate', h('div', null, h('p', { class: 'small muted' }, 'This person may be the same as another record.'),
    h('a', { class: 'btn btn-sm', href: '#/review' }, 'Open the review queue'))) : null;
  const right = h('div', { class: 'col-right' },
    card('Companies', affBody, { action: btn('Add', () => F.addAffiliation(ref), { small: true, ghost: true, iconName: 'plus' }) }),
    pathsCard(d.paths), referred, reviews, rel ? historyCard(rel.stage_history) : null);
  const node = h('div', null, head, banner, path, h('div', { class: 'record-grid' },
    h('div', null, relationshipCard(rel, target, E().rel_types), details), center, right));
  return { title: name, crumbs: [['People', '#/people'], name], node };
}

// ---------- boards ----------
function board(columns, { cardFor, keyOf, onMove }) {
  let dragKey = null;
  let dragged = false;
  const el = h('div', { class: 'board' });
  for (const c of columns) {
    const body = h('div', { class: 'col-body' });
    const col = h('section', { class: 'col', 'aria-label': c.title }, h('div', { class: 'col-head' },
      h('div', { class: 'col-title' }, c.title, h('span', { class: 'count' }, String(c.items.length))), c.sub ? h('div', { class: 'col-sub' }, c.sub) : null), body);
    for (const it of c.items) {
      const k = cardFor(it);
      k.draggable = true;
      k.addEventListener('dragstart', (e) => { dragKey = keyOf(it); dragged = true; k.classList.add('dragging'); e.dataTransfer.setData('text/plain', dragKey); e.dataTransfer.effectAllowed = 'move'; });
      k.addEventListener('dragend', () => { k.classList.remove('dragging'); setTimeout(() => { dragged = false; }, 0); });
      k.addEventListener('click', (e) => { if (dragged) { e.preventDefault(); e.stopImmediatePropagation(); } }, true);
      body.append(k);
    }
    if (!c.items.length) body.append(h('div', { class: 'empty small' }, 'Drop here'));
    col.addEventListener('dragover', (e) => { if (dragKey) { e.preventDefault(); col.classList.add('drop-target'); } });
    col.addEventListener('dragleave', (e) => { if (!col.contains(e.relatedTarget)) col.classList.remove('drop-target'); });
    col.addEventListener('drop', (e) => {
      e.preventDefault();
      col.classList.remove('drop-target');
      const key = dragKey;
      dragKey = null;
      const it = columns.flatMap((x) => x.items).find((i) => keyOf(i) === key);
      if (it && c.id !== (it.__col ?? '')) onMove(it, c.id);
    });
    el.append(col);
  }
  return el;
}

export const pipelineState = { group: null, type: '', tier: '', q: '', show: 'all' };
const GROUPS = { stage: 'Stage', type: 'Relationship type', tier: 'Tier' };
export async function pipeline() {
  const { rows } = await api('pipeline');
  const st = pipelineState;
  if (!st.group) st.group = rows.some((r) => r.stage) ? 'stage' : 'type';
  const holder = h('div', { class: 'contents' });
  const hint = h('div', { class: 'sub' });
  const typeCounts = {};
  rows.forEach((r) => { typeCounts[r.type] = (typeCounts[r.type] || 0) + 1; });
  const chips = h('div', { class: 'seg', role: 'group', 'aria-label': 'Relationship type' });
  const typeList = ['', ...E().rel_types.filter((t) => typeCounts[t])];
  function drawChips() {
    chips.hidden = st.group === 'type';
    chips.replaceChildren(...typeList.map((t) => h('button', { type: 'button', 'aria-pressed': String(st.type === t),
      onclick: () => { st.type = t; drawChips(); draw(); } }, t ? label(t) : 'All', h('span', { class: 'faint' }, ' ' + (t ? typeCounts[t] : rows.length)))));
  }
  function columnsFor(field) {
    if (field === 'stage') return [{ id: '', title: 'No stage' }, ...E().stages.map((s) => ({ id: s, title: label(s) }))];
    if (field === 'tier') return [{ id: '', title: 'No tier' }, ...E().tiers.map((t) => ({ id: t, title: 'Tier ' + t }))];
    return E().rel_types.filter((t) => typeCounts[t]).map((t) => ({ id: t, title: label(t) }));
  }
  function draw() {
    const field = st.group;
    hint.textContent = {
      stage: 'Relationships by stage. Drag a card to move it; a red edge means it is past its touch cadence.',
      type: 'Relationships by type. Drag a card to change its type; a red edge means it is past its touch cadence.',
      tier: 'Relationships by tier. Drag a card to re-tier it; a red edge means it is past its touch cadence.' }[field];
    const q = st.q.trim().toLowerCase();
    const shown = rows.filter((r) => (field === 'type' || !st.type || r.type === st.type) && (!st.tier || field === 'tier' || r.tier === st.tier)
      && (st.show === 'all' || r.record === st.show) && (!q || [r.name, r.org].some((v) => (v || '').toLowerCase().includes(q))));
    const cols = columnsFor(field).map((c) => ({ ...c, items: [] }));
    const byId = Object.fromEntries(cols.map((c) => [c.id, c]));
    for (const r of shown) {
      const c = byId[r[field] || ''] || byId[''];
      if (c) c.items.push({ ...r, __col: c.id });
    }
    for (const c of cols) {
      c.items.sort((a, b) => (b.due - a.due) || (TIER_ORDER[a.tier] ?? 9) - (TIER_ORDER[b.tier] ?? 9) || (a.name || '').localeCompare(b.name || ''));
      const due = c.items.filter((i) => i.due).length;
      c.sub = due ? `${due} due` : '\u00a0';
    }
    holder.replaceChildren(board(cols.filter((c) => c.id || c.items.length), {
      keyOf: (r) => r.key,
      cardFor: (r) => {
        const late = r.next_step_due && r.next_step_due < today();
        const href = r.key.startsWith('org-') ? '#/org/' + r.key.slice(4) : '#/person/' + r.key.slice(7);
        return h('a', { class: 'kcard' + (r.due ? ' rotting' : ''), href, title: r.due ? 'Past its touch cadence' : null },
          h('div', { class: 't' }, r.name || 'Unnamed'),
          r.org ? h('div', { class: 's' }, r.org) : null,
          h('div', { class: 'meta' }, field !== 'tier' ? tier(r.tier) : null, field !== 'type' ? pill(r.type) : null,
            field !== 'stage' && r.stage ? h('span', { class: 'pill' }, label(r.stage)) : null,
            h('span', { class: 'nowrap', title: r.last_touch ? 'Last touch ' + fmtDate(r.last_touch) : 'Never touched' }, icon('clock', 12)),
            h('span', null, r.days_since == null ? 'never' : shortAgo(r.days_since)), r.conflict ? h('span', { class: 'pill pill-conflict' }, 'Conflict') : null),
          r.next_step ? h('div', { class: 'step' + (late ? ' late' : '') }, icon('flag', 12), ' ', r.next_step, r.next_step_due ? ' · ' + fmtDate(r.next_step_due, true) : '') : null);
      },
      onMove: (r, to) => {
        const t = r.key.startsWith('org-') ? { org_id: Number(r.key.slice(4)) } : { person_id: Number(r.key.slice(7)) };
        const what = to ? (field === 'tier' ? 'Tier ' + to : label(to)) : 'no ' + field;
        act('crm_set_relationship', { ...t, ...(to ? { [field]: to } : { clear: [field] }) }, `${r.name}: ${what}`).catch(() => {});
      },
    }));
  }
  drawChips();
  const toolbar = h('div', { class: 'toolbar' },
    h('label', { class: 'check' }, 'Group by', select(Object.entries(GROUPS), st.group, { class: 'select select-sm', 'aria-label': 'Group by',
      onchange: (e) => { st.group = e.target.value; drawChips(); draw(); } })),
    chips,
    filterSelect(st, 'tier', E().tiers.map((t) => [t, 'Tier ' + t]), 'Any tier', draw),
    select([['all', 'Companies and people'], ['firm', 'Companies'], ['person', 'People']], st.show, { class: 'select select-sm', 'aria-label': 'Show',
      onchange: (e) => { st.show = e.target.value; draw(); } }),
    searchBox(st, 'Filter cards', draw));
  draw();
  const node = h('div', { class: 'board-wrap' }, h('div', { class: 'page-head' }, h('div', null, h('h1', null, 'Pipeline'), hint)), toolbar, holder);
  return { title: 'Pipeline', node, flush: true };
}

export const dealState = { q: '', offer: '' };
export async function deals() {
  const { rows } = await api('opportunities');
  const st = dealState;
  const holder = h('div', { class: 'contents' });
  function draw() {
    const q = st.q.trim().toLowerCase();
    const shown = rows.filter((r) => (!st.offer || r.offer === st.offer) && (!q || [r.org, r.person && r.person.name, r.notes].some((v) => (v || '').toLowerCase().includes(q))));
    const cols = E().opp_stages.map((s) => {
      const items = shown.filter((r) => r.stage === s).map((r) => ({ ...r, __col: s }));
      const total = items.reduce((n, r) => n + (r.value || 0), 0);
      return { id: s, title: label(s), items, sub: `${money(total)}${items.length ? '' : ''}` };
    });
    holder.replaceChildren(board(cols, {
      keyOf: (r) => 'opp-' + r.id,
      cardFor: (r) => h('a', { class: 'kcard', href: '#/org/' + r.org_id },
        h('div', { class: 't' }, r.org),
        h('div', { class: 'meta' }, h('span', { class: 'pill' }, label(r.offer)), r.value ? h('span', { class: 'value' }, money(r.value)) : null),
        h('div', { class: 's' }, [r.person ? r.person.name : null, r.source ? label(r.source) : null, r.closed ? 'closed ' + fmtDate(r.closed, true) : 'opened ' + ago(r.opened).toLowerCase()].filter(Boolean).join(' · '))),
      onMove: (r, stage) => act('crm_set_opportunity', { opportunity_id: r.id, stage }, `${r.org}: ${label(stage)}`).catch(() => {}),
    }));
  }
  const open = rows.filter((r) => r.stage !== 'won' && r.stage !== 'lost');
  const toolbar = h('div', { class: 'toolbar' },
    filterSelect(st, 'offer', E().offers, 'All offers', draw), searchBox(st, 'Filter opportunities', draw),
    h('span', { class: 'spacer' }), h('span', { class: 'count' }, `${open.length} open · ${money(open.reduce((n, r) => n + (r.value || 0), 0))}`));
  draw();
  const node = h('div', { class: 'board-wrap' }, pageHead('Opportunities', 'One sale of one offer to one company. Drag to move it along.',
    btn('New opportunity', () => F.newOpportunity(), { primary: true, iconName: 'plus' })), toolbar, holder);
  return { title: 'Opportunities', node, flush: true };
}

// ---------- review queue ----------
function side(rec, which, type) {
  if (!rec) return h('div', { class: 'review-side' }, 'Gone');
  const link = type === 'person' ? '#/person/' + rec.id : '#/org/' + rec.id;
  return h('div', { class: 'review-side' }, h('div', { class: 'label' }, which),
    h('h4', null, h('a', { class: 'name-link', href: link }, rec.name || 'Unnamed')),
    type === 'person' ? [
      rec.title ? h('div', { class: 'small' }, rec.title) : null,
      h('div', { class: 'small muted' }, (rec.emails || []).map((e) => e.email).join(', ') || 'no email'),
      h('div', { class: 'small' }, (rec.orgs || []).map((o) => o.name + (o.end_date ? ' (former)' : '')).join(', ') || 'no company'),
      h('div', { class: 'small faint' }, 'last touch ', rec.last_touch ? fmtDate(rec.last_touch, true) : 'never'),
    ] : [h('div', { class: 'small' }, label(rec.kind)), h('div', { class: 'small muted' }, (rec.domains || []).join(', ') || 'no domain')]);
}
export async function review() {
  const d = await api('review');
  const resolve = (it, resolution, keep, msg) => act('crm_review_queue', { action: 'resolve', review_id: it.review_id, resolution, ...(keep ? { keep } : {}) }, msg);
  const list = d.items.length ? d.items.map((it) => h('section', { class: 'card review-item' },
    h('div', { class: 'row-title' }, icon('merge'), label(it.record_type) + ': ' + label(it.reason)),
    h('div', { class: 'review-sides' }, side(it.a, 'A', it.record_type), side(it.b, 'B', it.record_type)),
    h('div', { class: 'review-actions' },
      btn('Same: keep A', () => resolve(it, 'same', 'a', 'Merged into A'), { primary: true, small: true }),
      btn('Same: keep B', () => resolve(it, 'same', 'b', 'Merged into B'), { small: true }),
      it.record_type === 'person' ? btn('Same person, moved firms', () => resolve(it, 'moved', 'b', 'Merged; older firm ended'), { small: true }) : null,
      btn('Different', () => resolve(it, 'different', null, 'Marked as different'), { small: true, ghost: true }))))
    : [emptyState('Nothing to review', 'Records that may be the same person or company land here instead of being merged.')];
  return { title: 'Review queue', node: h('div', null, pageHead('Review queue', `${plural(d.open, 'open item')}. Merges can be undone from Changes.`), list) };
}

// ---------- changes ----------
const TOOL_LABEL = { crm_upsert_org: 'Company edited', crm_upsert_person: 'Person edited', crm_log_touch: 'Touch logged',
  crm_set_relationship: 'Relationship set', crm_set_opportunity: 'Opportunity set', crm_set_conflict: 'Conflict set',
  crm_review_queue: 'Review resolved', crm_log_outbound: 'Note logged', crm_import: 'Import', crm_undo: 'Undo' };
export async function changes() {
  const d = await api('changes');
  const rows = d.batches || [];
  const table = rows.length ? h('div', { class: 'table-wrap' }, h('table', { class: 'grid' },
    h('thead', null, h('tr', null, ['When', 'Who', 'What', 'Changes', ''].map((t) => h('th', null, h('button', { type: 'button', tabindex: '-1' }, t))))),
    h('tbody', null, rows.map((b) => {
      const undone = b.undone >= b.changes;
      return h('tr', null,
        h('td', { class: 'nowrap' }, fmtDate((b.at || '').slice(0, 10), true), ' ', h('span', { class: 'faint' }, fmtTime(b.at))),
        h('td', null, b.caller),
        h('td', null, TOOL_LABEL[b.tool] || label(String(b.tool || '').replace(/^crm_/, '').replace(/^cli:/, ''))),
        h('td', { class: 'num' }, String(b.changes)),
        h('td', null, undone ? h('span', { class: 'pill' }, 'Undone') : btn('Undo', () => F.undoWithForce(b.batch_id), { small: true, iconName: 'undo' })));
    })))) : emptyState('No changes yet');
  return { title: 'Changes', node: h('div', null, pageHead('Changes', 'Every write, by people and agents, newest first. Undo reverses one batch.'), table) };
}

export async function notFound() {
  return { title: 'Not found', node: emptyState('Page not found', 'Use the sidebar or press ⌘K.') };
}
