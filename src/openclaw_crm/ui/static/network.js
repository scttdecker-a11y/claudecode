// The network map: every firm and person with a map group, laid out around you by group, sized by the time
// spent with them (meetings plus sent email), with the ties between firms. A small force layout of its own
// (no library), drawn as SVG. Names and subjects go into the page as text only.
import { ago, api, card, dot, emptyState, fmtDate, h, icon, label, pill, plural, state } from './core.js';
import { btn, dataTable, filterSelect, pageHead, searchBox } from './views.js';

const NS = 'http://www.w3.org/2000/svg';
function svgEl(tag, attrs = {}) {
  const el = document.createElementNS(NS, tag);
  for (const [k, v] of Object.entries(attrs)) if (v != null) el.setAttribute(k, String(v));
  return el;
}

const LOGO = /^data:image\/(png|jpe?g|gif|webp|svg\+xml);base64,[A-Za-z0-9+/=]+$/;
const LINK_NAME = { backs: 'Backing', dd: 'Diligence', svc: 'Service', partner: 'Partner', customer: 'Customer',
  board: 'Board', deal: 'Deal', comp: 'Competitor' };
const LINK_DASH = { dd: '4 3', svc: '1 3', customer: '6 2 1 2', deal: '2 2', comp: '8 3' };
const LINK_WIDTH = { backs: 1.8, board: 2.2 };
const RECENCY = ['Active', 'Recent', 'Dormant', 'No contact found'];
const RECENCY_TEXT = { Active: 'Active', Recent: 'Recent', Dormant: 'Dormant', 'No contact found': 'No contact' };
const SEG = { Active: 'Active', Recent: 'Recent', Dormant: 'Dormant', 'No contact found': 'none' };
const GROUP_SLOTS = 10; // --g0 … --g9 in app.css: eight hues in a fixed order, then two neutrals

export const netState = { sel: '', cat: '', rec: '', q: '', sort: 'meetings', dir: 1, limit: 300 };
const layoutCache = { sig: '', pos: new Map() };

const num = (v) => Number(v) || 0;
const fmtN = (v) => num(v).toLocaleString();
const recordHref = (key) => { const m = /^(org|person)-(\d+)$/.exec(key || ''); return m ? `#/${m[1]}/${m[2]}` : null; };
const personHref = (key) => { const m = /-person-(\d+)$/.exec(key || ''); return m ? '#/person/' + m[1] : null; };
const initials = (name) => String(name || '').split(/\s+/).filter((w) => /^[\p{L}\p{N}]/u.test(w)).slice(0, 2)
  .map((w) => w[0].toUpperCase()).join('');

// A group keeps its color whatever is filtered: the color follows its place among all groups.
function groupVar(cat) {
  const cats = (state.boot && state.boot.enums.categories) || [];
  const i = cats.findIndex((c) => c.key === cat);
  return `var(--g${i < 0 ? GROUP_SLOTS - 1 : Math.min(i, GROUP_SLOTS - 1)})`;
}
function gdot(cat) {
  const el = h('span', { class: 'gdot', 'aria-hidden': 'true' });
  el.style.background = groupVar(cat);
  return el;
}

// ---------- layout ----------
// Each group gets an anchor on a ring around you, with an arc in proportion to the room its circles need;
// then a few hundred steps of pull to the anchor, collision and a short-range push settle the circles.
function layout(nodes, groups, W, H, cx, cy, youR) {
  const sig = `${W}|${H}|${nodes.map((d) => `${d.key}:${d.cat}:${d.rad.toFixed(1)}`).join(',')}`;
  if (sig === layoutCache.sig) {
    for (const d of nodes) [d.x, d.y] = layoutCache.pos.get(d.key);
    return;
  }
  const R = Math.min(W, H) * 0.36;
  const room = new Map(groups.map((g) => [g.key, 0]));
  for (const d of nodes) room.set(d.cat, room.get(d.cat) + (d.rad + 2) ** 2);
  for (const [k, v] of room) room.set(k, Math.sqrt(v));
  const total = [...room.values()].reduce((a, b) => a + b, 0) || 1;
  const anchor = new Map();
  let at = -Math.PI / 2;
  for (const g of groups) {
    const span = (2 * Math.PI * room.get(g.key)) / total;
    anchor.set(g.key, [cx + R * Math.cos(at + span / 2), cy + R * Math.sin(at + span / 2)]);
    at += span;
  }
  nodes.forEach((d, i) => {
    [d.ax, d.ay] = anchor.get(d.cat);
    const a = i * 2.399963;
    const rr = 5 * Math.sqrt((i % 50) + 1);
    d.x = d.ax + rr * Math.cos(a);
    d.y = d.ay + rr * Math.sin(a);
    d.vx = 0;
    d.vy = 0;
  });
  const you = { fixed: true, x: cx, y: cy, vx: 0, vy: 0, rad: youR * 2.2 };
  const all = [you, ...nodes];
  const n = all.length;
  const decay = 1 - Math.pow(0.001, 1 / 300);
  let alpha = 1;
  for (let t = 0; t < 300; t += 1) {
    alpha -= alpha * decay;
    for (const d of nodes) {
      d.vx += (d.ax - d.x) * 0.06 * alpha;
      d.vy += (d.ay - d.y) * 0.06 * alpha;
    }
    for (let pass = 0; pass < 2; pass += 1) {
      for (let i = 0; i < n; i += 1) {
        const a = all[i];
        for (let j = i + 1; j < n; j += 1) {
          const b = all[j];
          const r = a.rad + b.rad + 4;
          let dx = a.x + a.vx - b.x - b.vx;
          let dy = a.y + a.vy - b.y - b.vy;
          let l = dx * dx + dy * dy;
          if (l >= r * r) continue;
          if (l === 0) { dx = 1e-3 * (j - i); dy = 1e-3; l = dx * dx + dy * dy; }
          l = Math.sqrt(l);
          const m = (r - l) / l;
          dx *= m;
          dy *= m;
          const share = a.fixed ? 0 : b.fixed ? 1 : (b.rad * b.rad) / (a.rad * a.rad + b.rad * b.rad);
          a.vx += dx * share;
          a.vy += dy * share;
          b.vx -= dx * (1 - share);
          b.vy -= dy * (1 - share);
        }
      }
    }
    for (let i = 0; i < n; i += 1) {
      const a = all[i];
      for (let j = i + 1; j < n; j += 1) {
        const b = all[j];
        const dx = b.x - a.x;
        const dy = b.y - a.y;
        let l = dx * dx + dy * dy;
        if (l >= 140 * 140) continue;
        if (l < 1) l = Math.sqrt(l) || 1;
        const f = (-7 * alpha) / l;
        a.vx += dx * f;
        a.vy += dy * f;
        b.vx -= dx * f;
        b.vy -= dy * f;
      }
    }
    for (const d of nodes) {
      d.vx *= 0.6;
      d.vy *= 0.6;
      d.x = Math.max(d.rad + 2, Math.min(W - d.rad - 2, d.x + d.vx));
      d.y = Math.max(d.rad + 2, Math.min(H - d.rad - 18, d.y + d.vy));
    }
    you.vx = 0;
    you.vy = 0;
  }
  layoutCache.sig = sig;
  layoutCache.pos = new Map(nodes.map((d) => [d.key, [d.x, d.y]]));
}

// ---------- the page ----------
export async function network(focus) {
  const d = await api('network');
  if (focus) {
    netState.sel = focus;
    history.replaceState(null, '', '#/network');
  }
  const firms = d.firms || [];
  const links = d.links || [];
  const logos = new Map(Object.entries(d.logos || {}).filter(([, v]) => typeof v === 'string' && LOGO.test(v)));
  const byKey = new Map(firms.map((r) => [r.key, r]));
  if (netState.sel && !byKey.has(netState.sel)) netState.sel = '';
  const peopleBy = new Map();
  for (const p of d.people || []) {
    if (!peopleBy.has(p.node)) peopleBy.set(p.node, []);
    peopleBy.get(p.node).push(p);
  }
  const groupMap = new Map();
  for (const r of firms) {
    if (!groupMap.has(r.category)) {
      groupMap.set(r.category, { key: r.category, label: r.category_label || r.category, sort: num(r.category_sort),
        total: 0, Active: 0, Recent: 0, Dormant: 0, 'No contact found': 0 });
    }
    const g = groupMap.get(r.category);
    g.total += 1;
    g[RECENCY.includes(r.recency) ? r.recency : 'No contact found'] += 1;
  }
  const groups = [...groupMap.values()].sort((a, b) => a.sort - b.sort || a.label.localeCompare(b.label));
  const ties = links.filter((l) => byKey.has(l.a) && byKey.has(l.b));
  const top = [...firms].sort((a, b) => num(b.weight) - num(a.weight) || String(a.name).localeCompare(String(b.name)));

  if (!firms.length) {
    return { title: 'Network', node: h('div', null, pageHead('Network'),
      card(null, emptyState('No one is on the map yet',
        'A firm or person shows here once it has a map group: import the relationship map with crm import network_map.'))) };
  }

  const st = netState;
  const filtering = () => !!(st.cat || st.rec || st.q.trim());
  function keep(r) {
    const q = st.q.trim().toLowerCase();
    return (!st.cat || r.category === st.cat) && (!st.rec || r.recency === st.rec)
      && (!q || [r.name, r.domain, r.category_label, ...(peopleBy.get(r.key) || []).map((p) => p.name)]
        .join(' ').toLowerCase().includes(q));
  }

  // ----- header, KPIs and filters
  const asOf = firms[0].as_of;
  const through = firms.reduce((m, r) => (r.counted_through && r.counted_through > m ? r.counted_through : m), '');
  const individuals = firms.filter((r) => r.record === 'person').length;
  const sub = [`${plural(firms.length - individuals, 'firm')} and ${plural(individuals, 'individual')} in ${plural(groups.length, 'group')}`,
    through ? `map counts through ${fmtDate(through)}, then the CRM's own` : null].filter(Boolean).join(' · ');

  const kpiBtns = [];
  const kpi = (rec, text, value, subText) => {
    const b = h('button', { type: 'button', class: 'card kpi kpi-btn', 'aria-pressed': rec ? String(st.rec === rec) : null,
      onclick: () => {
        if (rec) st.rec = st.rec === rec ? '' : rec;
        else { st.rec = ''; st.cat = ''; st.q = ''; search.value = ''; }
        recSel.value = st.rec;
        update();
      } },
    h('div', { class: 'kpi-label' }, rec ? dot(rec) : icon('network', 14), text),
    h('div', { class: 'kpi-value' }, value), h('div', { class: 'kpi-sub' }, subText));
    b.dataset.rec = rec;
    kpiBtns.push(b);
    return b;
  };
  const count = (rec) => firms.filter((r) => r.recency === rec).length;
  const kpis = h('div', { class: 'kpis' },
    kpi('', 'On the map', fmtN(firms.length), `as of ${fmtDate(asOf)}`),
    kpi('Active', 'Active', fmtN(count('Active')), 'in touch within 60 days'),
    kpi('Recent', 'Recent', fmtN(count('Recent')), 'within six months'),
    kpi('Dormant', 'Dormant', fmtN(count('Dormant')), `longer ago · ${fmtN(count('No contact found'))} never`));

  const shownCount = h('span', { class: 'count' });
  const clearBtn = btn('Clear', () => { st.cat = ''; st.rec = ''; st.q = ''; st.sel = ''; search.value = ''; recSel.value = ''; update(); drawPanel(); },
    { small: true, ghost: true, iconName: 'x' });
  const search = searchBox(st, 'Find a firm or person', () => update());
  const recSel = filterSelect(st, 'rec', RECENCY.map((r) => [r, RECENCY_TEXT[r]]), 'Any recency', () => update());
  const chipBox = h('div', { class: 'chips net-chips', role: 'group', 'aria-label': 'Groups' });
  const chip = (key, text, n) => h('button', { type: 'button', class: 'chip net-chip', 'aria-pressed': String(st.cat === key),
    onclick: () => { st.cat = key && st.cat === key ? '' : key; update(); } },
  key ? gdot(key) : null, text, h('span', { class: 'faint' }, fmtN(n)));
  function drawChips() {
    chipBox.replaceChildren(chip('', 'All', firms.length), ...groups.map((g) => chip(g.key, g.label, g.total)));
  }
  const toolbar = h('div', { class: 'toolbar' }, search, recSel, clearBtn, h('span', { class: 'spacer' }), shownCount);

  // ----- the map
  const box = h('div', { class: 'net-map' });
  const tip = h('div', { class: 'net-tip', hidden: true });
  let els = null;
  let lastW = 0;
  const ro = new ResizeObserver(() => {
    if (!box.isConnected) { ro.disconnect(); return; }
    const w = Math.floor(box.clientWidth);
    if (w > 0 && Math.abs(w - lastW) > 24) { lastW = w; build(w); }
  });
  ro.observe(box);

  function showTip(e, r) {
    const lines = [h('div', { class: 't' }, r.name),
      h('div', { class: 's' }, [r.category_label, r.record === 'person' ? 'Individual' : null, r.relationship ? label(r.relationship) : null].filter(Boolean).join(' · ')),
      h('div', null, `${fmtN(r.meetings)} meetings · ${fmtN(r.emails)} emails sent`),
      h('div', null, r.last ? `Last contact ${fmtDate(r.last)} · ${RECENCY_TEXT[r.recency] || r.recency}` : 'No contact found')];
    if (num(r.people)) lines.push(h('div', { class: 's' }, plural(num(r.people), 'person', 'people')));
    tip.replaceChildren(...lines);
    tip.hidden = false;
    const rect = box.getBoundingClientRect();
    const px = e.clientX - rect.left;
    const py = e.clientY - rect.top;
    const tw = tip.offsetWidth;
    const th = tip.offsetHeight;
    tip.style.left = `${Math.max(0, Math.min(px + 14, box.clientWidth - tw))}px`;
    tip.style.top = `${py + 16 + th > box.clientHeight ? Math.max(0, py - th - 10) : py + 16}px`;
  }

  function build(W) {
    const H = Math.round(Math.max(440, Math.min(780, W * 0.8)));
    const scale = Math.max(0.5, Math.min(1.1, Math.min(W, H) / 700));
    const wmax = Math.max(1, ...firms.map((r) => num(r.weight)));
    const nodes = firms.map((r) => ({ r, key: r.key, cat: r.category, rad: (5 + 21 * Math.sqrt(num(r.weight) / wmax)) * scale }));
    const cx = W / 2;
    const cy = H / 2;
    const youR = 12 * scale;
    layout(nodes, groups, W, H, cx, cy, youR);
    const at = new Map(nodes.map((n) => [n.key, n]));

    const top5 = top.slice(0, 5).map((r) => r.name).join(', ');
    const svg = svgEl('svg', { width: W, height: H, viewBox: `0 0 ${W} ${H}`, class: 'net-svg', role: 'img',
      'aria-label': `Network map of ${firms.length} firms and people in ${groups.length} groups, sized by meetings and sent email, with ${ties.length} ties between firms. The most time goes to ${top5}.` });
    const bg = svgEl('rect', { width: W, height: H, class: 'net-bg' });
    bg.addEventListener('click', () => { if (st.sel) select(''); });
    const gSpokes = svgEl('g');
    const gLinks = svgEl('g');
    const gNodes = svgEl('g');
    const gLabels = svgEl('g', { class: 'net-labels' });

    const spokes = nodes.filter((n) => n.r.recency === 'Active').map((n) => {
      const line = svgEl('line', { x1: cx, y1: cy, x2: n.x, y2: n.y, class: 'net-spoke' });
      gSpokes.append(line);
      return { n, line };
    });
    const you = svgEl('g', { transform: `translate(${cx},${cy})` });
    const youText = svgEl('text', { class: 'net-you-t' });
    youText.textContent = 'You';
    youText.style.fontSize = `${Math.max(8, 10 * scale)}px`;
    you.append(svgEl('circle', { r: youR, class: 'net-you' }), youText);
    gSpokes.append(you);

    const tieEls = ties.map((l) => {
      const a = at.get(l.a);
      const b = at.get(l.b);
      const line = svgEl('line', { x1: a.x, y1: a.y, x2: b.x, y2: b.y, class: 'net-link' });
      line.style.strokeWidth = String(LINK_WIDTH[l.code] || 1.2);
      if (LINK_DASH[l.code]) line.style.strokeDasharray = LINK_DASH[l.code];
      gLinks.append(line);
      return { l, line };
    });

    const nodeEls = nodes.map((n) => {
      const roomy = n.rad >= 8;
      const g = svgEl('g', { class: 'net-node', transform: `translate(${n.x},${n.y})` });
      const logo = roomy ? logos.get(String(n.r.domain || '').toLowerCase()) : null;
      const back = svgEl('circle', { r: n.rad });
      back.style.fill = logo ? '#fff' : roomy ? 'var(--panel)' : groupVar(n.cat); // logos are drawn for white
      g.append(back);
      if (logo) {
        g.append(svgEl('image', { href: logo, x: -n.rad * 0.66, y: -n.rad * 0.66, width: n.rad * 1.32, height: n.rad * 1.32,
          preserveAspectRatio: 'xMidYMid meet' }));
      } else if (roomy) {
        const t = svgEl('text', { class: 'net-ini' });
        t.textContent = initials(n.r.name);
        t.style.fontSize = `${Math.max(8, Math.min(14, n.rad * 0.7))}px`;
        g.append(t);
      }
      const ring = svgEl('circle', { r: n.rad, class: 'net-ring' });
      if (n.r.record === 'person') ring.style.strokeDasharray = '3 2';
      g.append(ring);
      g.addEventListener('pointerenter', (e) => showTip(e, n.r));
      g.addEventListener('pointermove', (e) => showTip(e, n.r));
      g.addEventListener('pointerleave', () => { tip.hidden = true; });
      g.addEventListener('click', (e) => { e.stopPropagation(); select(n.key); });
      gNodes.append(g);
      return { n, g, ring, roomy };
    });

    svg.append(bg, gSpokes, gLinks, gNodes, gLabels);
    box.replaceChildren(svg, tip);
    els = { W, H, at, spokes, tieEls, nodeEls, gNodes, gLabels };
    paint();
  }

  function paint() {
    if (!els) return;
    const sel = st.sel && byKey.has(st.sel) ? st.sel : '';
    const near = new Set(sel ? [sel] : []);
    if (sel) for (const l of ties) { if (l.a === sel) near.add(l.b); if (l.b === sel) near.add(l.a); }
    const f = filtering();
    const lit = (r) => (sel ? near.has(r.key) : !f || keep(r));
    for (const s of els.spokes) s.line.style.opacity = lit(s.n.r) ? '0.9' : '0.15';
    for (const t of els.tieEls) {
      const touches = sel && (t.l.a === sel || t.l.b === sel);
      t.line.style.stroke = touches ? 'var(--text)' : 'var(--muted)';
      t.line.style.opacity = String(sel ? (touches ? 0.9 : 0.06)
        : f ? (lit(byKey.get(t.l.a)) && lit(byKey.get(t.l.b)) ? 0.6 : 0.06) : 0.4);
    }
    for (const e of els.nodeEls) {
      const on = e.n.key === sel;
      e.g.style.opacity = lit(e.n.r) ? '1' : '0.16';
      e.ring.style.stroke = on ? 'var(--text)' : groupVar(e.n.cat);
      e.ring.style.strokeWidth = String(on ? 3 : e.roomy ? 2 : 1);
      if (on) els.gNodes.append(e.g);
    }
    // Labels in order of size; one that would overlap a label already placed is left off.
    const named = sel ? [byKey.get(sel), ...top.filter((r) => near.has(r.key) && r.key !== sel)]
      : (f ? top.filter(keep) : top).slice(0, els.W >= 700 ? 14 : 6);
    els.gLabels.replaceChildren();
    const placed = [];
    for (const r of named) {
      const n = els.at.get(r.key);
      const y = Math.min(els.H - 4, n.y + n.rad + 13);
      const t = svgEl('text', { class: 'net-lbl', 'text-anchor': 'middle', y });
      t.textContent = r.name;
      els.gLabels.append(t);
      const w = t.getComputedTextLength() || 0;
      const x = Math.max(w / 2 + 2, Math.min(els.W - w / 2 - 2, n.x));
      const b = [x - w / 2 - 2, y - 11, x + w / 2 + 2, y + 3];
      if (r.key !== sel && placed.some((p) => b[0] < p[2] && b[2] > p[0] && b[1] < p[3] && b[3] > p[1])) { t.remove(); continue; }
      t.setAttribute('x', String(x));
      placed.push(b);
    }
  }

  const keyBox = h('div', { class: 'net-key' },
    h('span', null, 'Size: meetings and sent email'),
    h('span', null, lineSample(null, 1), 'Line to You: in touch within 60 days'),
    h('span', null, ringSample(), 'Dashed ring: an individual'),
    ...[...new Set(ties.map((l) => l.code))].sort((a, b) => Object.keys(LINK_NAME).indexOf(a) - Object.keys(LINK_NAME).indexOf(b))
      .map((code) => h('span', null, lineSample(code), LINK_NAME[code] || code)));
  const mapCard = h('section', { class: 'card net-map-card' },
    h('div', { class: 'card-head' }, h('h2', null, 'Map'), h('span', { class: 'faint' }, 'Hover for counts, click to select')),
    box, keyBox);

  // ----- side panel: who gets the most time, or the selected firm or person
  const panel = h('section', { class: 'card net-panel' });
  function drawPanel() {
    const r = byKey.get(st.sel);
    if (!r) {
      const shown = top.filter((x) => num(x.weight) > 0).slice(0, 14);
      const wmax = shown.length ? num(shown[0].weight) : 1;
      panel.replaceChildren(h('div', { class: 'card-head' }, h('h2', null, 'Most time')),
        h('div', { class: 'card-body' }, shown.length ? h('ol', { class: 'net-top' }, shown.map((x) => {
          const fill = h('span', { class: 'net-fill' });
          fill.style.width = `${Math.max(2, (100 * num(x.weight)) / wmax)}%`;
          fill.style.background = groupVar(x.category);
          return h('li', null, h('button', { type: 'button', class: 'linkbtn', onclick: () => select(x.key) }, x.name),
            h('span', { class: 'v' }, `${fmtN(x.meetings)} mtgs · ${fmtN(x.emails)} emails`),
            h('span', { class: 'net-track', 'aria-hidden': 'true' }, fill));
        })) : emptyState('No meetings or email yet')));
      return;
    }
    const href = recordHref(r.key);
    const stat = (k, v) => [h('dt', null, k), h('dd', null, v)];
    const tieItems = ties.filter((l) => l.a === r.key || l.b === r.key).map((l) => {
      const other = byKey.get(l.a === r.key ? l.b : l.a);
      return h('li', null, h('span', { class: 'muted' }, `${LINK_NAME[l.code] || l.code}: `),
        h('button', { type: 'button', class: 'linkbtn', onclick: () => select(other.key) }, other.name),
        l.label ? h('span', { class: 'muted' }, ` · ${l.label}`) : null);
    });
    const ppl = peopleBy.get(r.key) || [];
    const pplItems = ppl.slice(0, 15).map((p) => {
      const ph = personHref(p.key);
      const bits = [p.role, num(p.meetings) ? plural(num(p.meetings), 'meeting') : '', p.last ? `last ${fmtDate(p.last)}` : ''].filter(Boolean);
      return h('li', null, ph ? h('a', { class: 'name-link', href: ph }, p.name) : p.name,
        bits.length ? h('span', { class: 'muted' }, ` · ${bits.join(' · ')}`) : null);
    });
    if (ppl.length > 15) pplItems.push(h('li', { class: 'muted' }, `and ${fmtN(ppl.length - 15)} more`));
    const recent = String(r.recent || '').split('\n').filter(Boolean).map((s) => h('li', null, s));
    const list = (title, items, empty) => h('div', { class: 'net-sec' }, h('h3', null, title),
      h('ul', { class: 'net-list' }, items.length ? items : h('li', { class: 'faint' }, empty)));
    panel.replaceChildren(
      h('div', { class: 'card-head' }, h('h2', null, r.record === 'person' ? 'Individual' : 'Firm'),
        h('button', { type: 'button', class: 'btn btn-ghost icon-btn', 'aria-label': 'Clear the selection', title: 'Clear the selection',
          onclick: () => select('') }, icon('x', 15))),
      h('div', { class: 'card-body net-detail' },
        h('div', { class: 'ttl' }, gdot(r.category), h('span', null, r.name)),
        h('div', { class: 'sub' }, r.category_label, r.relationship ? pill(r.relationship) : null),
        href ? h('a', { class: 'btn btn-sm', href }, r.record === 'person' ? 'Open person' : 'Open company', icon('arrow', 13)) : null,
        h('dl', { class: 'net-stats' },
          stat('Meetings', fmtN(r.meetings)), stat('Emails sent', fmtN(r.emails)),
          stat('First contact', r.first ? fmtDate(r.first) : '—'), stat('Last contact', r.last ? fmtDate(r.last) : '—'),
          stat('Recency', h('span', null, dot(r.recency), ' ', RECENCY_TEXT[r.recency] || r.recency,
            r.days_since != null ? `, ${fmtN(r.days_since)} days` : ''))),
        r.note ? h('p', { class: 'net-note' }, r.note) : null,
        list('Ties', tieItems, 'None recorded'),
        list('People', pplItems, r.record === 'person' ? 'An individual, shown on their own' : 'None recorded'),
        list('Recent subjects', recent, 'None kept')));
  }

  // ----- by group: how much of each group is active
  const gmax = Math.max(1, ...groups.map((g) => g.total));
  const groupRows = groups.map((g) => {
    const stack = h('span', { class: 'net-stack', 'aria-hidden': 'true' });
    stack.style.width = `${Math.max(4, (100 * g.total) / gmax)}%`;
    for (const rec of RECENCY) {
      if (!g[rec]) continue;
      const seg = h('span', { class: 'net-seg seg-' + SEG[rec] });
      seg.style.flexGrow = String(g[rec]);
      stack.append(seg);
    }
    const b = h('button', { type: 'button', class: 'net-gbar', 'aria-pressed': String(st.cat === g.key),
      title: `${g.label}: ${RECENCY.map((rec) => `${RECENCY_TEXT[rec]} ${g[rec]}`).join(', ')}`,
      onclick: () => { st.cat = st.cat === g.key ? '' : g.key; update(); } },
    h('span', { class: 'net-gname' }, gdot(g.key), h('span', { class: 'ellipsis' }, g.label)),
    h('span', { class: 'net-gval' }, `${g.Active} of ${g.total} active`), stack);
    b.dataset.cat = g.key;
    return b;
  });
  const groupCard = card('By group', h('div', { class: 'net-groups' }, groupRows), {
    action: h('div', { class: 'net-legend' }, RECENCY.map((rec) => h('span', null, h('span', { class: 'net-sw seg-' + SEG[rec] }), RECENCY_TEXT[rec]))),
  });

  // ----- table
  const cols = [
    { key: 'name', label: 'Name', cell: (r) => h('div', { class: 'cell-name' }, gdot(r.category),
      h('div', { class: 'row-main' }, h('div', { class: 'nm' }, r.name), h('div', { class: 'sb' }, r.domain || (r.record === 'person' ? 'Individual' : '')))),
    sort: (r) => String(r.name).toLowerCase() },
    { key: 'group', label: 'Group', cell: (r) => h('span', { class: 'muted' }, r.category_label), sort: (r) => num(r.category_sort) },
    { key: 'last', label: 'Last contact', cell: (r) => h('span', { class: 'nowrap', title: r.last ? fmtDate(r.last) : 'No contact found' },
      dot(r.recency), ' ', r.last ? ago(r.last) : h('span', { class: 'faint' }, 'Never')), sort: (r) => (r.days_since == null ? 1e9 : r.days_since) },
    { key: 'meetings', label: 'Meetings', num: true, cell: (r) => fmtN(r.meetings), sort: (r) => -num(r.meetings) * 1e6 - num(r.emails) },
    { key: 'emails', label: 'Emails sent', num: true, cell: (r) => fmtN(r.emails), sort: (r) => -num(r.emails) },
    { key: 'people', label: 'People', num: true, cell: (r) => (r.record === 'person' ? h('span', { class: 'faint' }, '—') : fmtN(r.people)), sort: (r) => -num(r.people) },
    { key: 'rel', label: 'Relationship', cell: (r) => pill(r.relationship), sort: (r) => r.relationship || '~' },
  ];
  const tableHolder = h('div');
  function drawTable() {
    const rows = firms.filter(keep);
    shownCount.textContent = filtering() ? `${fmtN(rows.length)} of ${fmtN(firms.length)} on the map` : `${fmtN(firms.length)} on the map`;
    tableHolder.replaceChildren(dataTable({ cols, st, rows, rowKey: (r) => r.key, emptyText: 'Try clearing a filter.',
      onRow: (r) => { select(r.key, false); mapCard.scrollIntoView({ block: 'start', behavior: 'smooth' }); } }));
    markRows();
  }
  function markRows() {
    for (const tr of tableHolder.querySelectorAll('tbody tr')) tr.classList.toggle('is-sel', tr.dataset.key === st.sel);
  }

  function select(key, toggle = true) {
    st.sel = toggle && st.sel === key ? '' : key;
    tip.hidden = true;
    paint();
    drawPanel();
    markRows();
    clearBtn.hidden = !(filtering() || st.sel);
  }
  function update() {
    drawChips();
    for (const b of kpiBtns) if (b.dataset.rec) b.setAttribute('aria-pressed', String(st.rec === b.dataset.rec));
    for (const b of groupRows) b.setAttribute('aria-pressed', String(st.cat === b.dataset.cat));
    clearBtn.hidden = !(filtering() || st.sel);
    paint();
    drawTable();
  }

  drawPanel();
  update();
  const node = h('div', null,
    pageHead('Network', sub),
    kpis, toolbar, chipBox,
    h('div', { class: 'net-grid' }, h('div', { class: 'col-left' }, mapCard, groupCard), h('div', { class: 'col-right' }, panel)),
    h('div', { class: 'net-table-head' }, h('h2', null, 'Everyone on the map'), h('span', { class: 'faint' }, 'Click a row to find it on the map')),
    tableHolder);
  return { title: 'Network', node };
}

function lineSample(code, width) {
  const svg = svgEl('svg', { width: 26, height: 8, 'aria-hidden': 'true', class: 'net-sample' });
  const line = svgEl('line', { x1: 1, y1: 4, x2: 25, y2: 4 });
  line.style.strokeWidth = String(width || LINK_WIDTH[code] || 1.2);
  if (LINK_DASH[code]) line.style.strokeDasharray = LINK_DASH[code];
  if (!code) line.style.stroke = 'var(--faint)';
  svg.append(line);
  return svg;
}
function ringSample() {
  const svg = svgEl('svg', { width: 14, height: 14, 'aria-hidden': 'true', class: 'net-sample' });
  const c = svgEl('circle', { cx: 7, cy: 7, r: 5.5 });
  c.style.fill = 'none';
  c.style.strokeDasharray = '3 2';
  svg.append(c);
  return svg;
}
