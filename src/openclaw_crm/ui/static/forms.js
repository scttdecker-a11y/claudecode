// The app's dialogs: log a touch, new company, new person, new opportunity, add a conflict.
import { act, addDays, api, avatar, field, fmtDate, h, icon, label, modal, select, state, toast, today, typeahead, undoBatches } from './core.js';

function enums() { return state.boot.enums; }
function go(hash) { if (location.hash === hash) state.refresh && state.refresh(); else location.hash = hash; }

const CHANNEL_ICONS = { call: 'call', meeting: 'meeting', email: 'email', text: 'text', other: 'other' };

// Log a call, meeting, email or text the sync jobs cannot see. Subject lines only.
export function logTouch({ org = null, people = [], person = null } = {}) {
  let channel = 'call';
  const seg = h('div', { class: 'seg', role: 'group', 'aria-label': 'Channel' });
  for (const c of ['call', 'meeting', 'email', 'text', 'other']) {
    seg.append(h('button', { type: 'button', 'aria-pressed': String(c === channel), onclick: (e) => {
      channel = c;
      seg.querySelectorAll('button').forEach((b) => b.setAttribute('aria-pressed', String(b === e.currentTarget)));
    } }, icon(CHANNEL_ICONS[c], 14), label(c)));
  }
  const date = h('input', { class: 'input', type: 'date', value: today(), max: today(), required: true });
  const subject = h('input', { class: 'input', type: 'text', maxlength: 300,
    placeholder: 'A short label, e.g. "Q1 planning call" (never the content)' });
  const chosen = new Map();
  if (person) chosen.set(person.id, person);
  const chips = h('div', { class: 'chips' });
  function drawChips() {
    chips.replaceChildren(...[...new Map([...people.map((p) => [p.id, p]), ...chosen]).values()].map((p) => h('button', {
      type: 'button', class: 'chip', 'aria-pressed': String(chosen.has(p.id)),
      onclick: () => { if (chosen.has(p.id)) chosen.delete(p.id); else chosen.set(p.id, p); drawChips(); },
    }, avatar(p.name, { size: 'sm' }), p.name || 'Unnamed')));
  }
  drawChips();
  const personPicker = typeahead({ recordType: 'person', placeholder: 'Add a person…', onPick: (p, w) => {
    chosen.set(p.id, p); w.clear(); drawChips();
  } });
  const orgPicker = org ? null : typeahead({ recordType: 'org', placeholder: 'Company (optional)' });
  const body = h('div', { class: 'stack' },
    seg,
    h('div', { class: 'field-row' }, field('Date', date), org ? field('Company', h('div', { class: 'static-value' }, org.name)) : field('Company', orgPicker)),
    field('Subject', subject),
    field('People', h('div', { class: 'field' }, chips, personPicker)));
  modal('Log a touch', body, { submit: 'Log touch', onSubmit: async () => {
    const orgVal = org || (orgPicker && orgPicker.value());
    const ids = [...chosen.keys()];
    if (!ids.length && !orgVal) throw new Error('Choose at least one person or a company.');
    const args = { channel, subject: subject.value.trim() || null, person_ids: ids,
      direction: channel === 'email' ? 'out' : 'both' };
    if (date.value && date.value !== today()) args.at = date.value;
    if (orgVal) args.org_id = orgVal.id;
    await act('crm_log_touch', args, `${label(channel)} logged`);
  } });
}

// Keep a due firm or person off the Today list until a date. No touch is logged.
function addMonths(iso, n) {
  const [y, m, d] = iso.split('-').map(Number);
  const last = new Date(Date.UTC(y, m + n, 0)).getUTCDate();  // Jan 31 plus a month is the end of February
  return new Date(Date.UTC(y, m - 1 + n, Math.min(d, last))).toISOString().slice(0, 10);
}
export function putOff(target, name) {
  const choices = [['1 month', addMonths(today(), 1)], ['3 months', addMonths(today(), 3)]];
  const date = h('input', { class: 'input', type: 'date', value: choices[0][1], min: addDays(today(), 1), required: true,
    oninput: () => mark() });
  const seg = h('div', { class: 'seg', role: 'group', 'aria-label': 'For how long' }, choices.map(([text, iso]) =>
    h('button', { type: 'button', dataset: { iso }, onclick: () => { date.value = iso; mark(); } }, text)));
  const mark = () => seg.querySelectorAll('button').forEach((b) => b.setAttribute('aria-pressed', String(b.dataset.iso === date.value)));
  mark();
  modal(`Not now: ${name}`, h('div', { class: 'stack' }, seg, field('Back on the list on', date)), {
    submit: 'Put off', onSubmit: () => act('crm_set_relationship', { ...target, put_off_until: date.value },
      `${name} put off until ${fmtDate(date.value, true)}`) });
}

export function newCompany() {
  const name = h('input', { class: 'input', type: 'text', required: true, placeholder: 'Company name' });
  const domain = h('input', { class: 'input', type: 'text', placeholder: 'example.com' });
  const kind = select(enums().org_kinds, 'company');
  const orgTypes = enums().rel_types.filter((t) => !enums().person_rel_types.includes(t));
  const type = select([['', 'Not tracked yet'], ...orgTypes.map((t) => [t, label(t)])], '');
  const tier = select([['', '—'], ...enums().tiers.map((t) => [t, t])], '');
  modal('New company', h('div', { class: 'stack' },
    field('Name', name), h('div', { class: 'field-row' }, field('Domain', domain), field('Kind', kind)),
    h('div', { class: 'field-row' }, field('Relationship', type), field('Tier', tier))), {
    submit: 'Create company', onSubmit: async () => {
      const args = { name: name.value.trim(), kind: kind.value };
      if (domain.value.trim()) args.domains = [domain.value.trim()];
      const res = await api('crm_upsert_org', args);
      const batches = [res.batch_id];
      if (type.value) {
        const rel = await api('crm_set_relationship', { org_id: res.org_id, type: type.value, ...(tier.value ? { tier: tier.value } : {}) });
        batches.push(rel.batch_id);
      }
      toast(res.created ? `${args.name} created` : `${args.name} already existed; updated`, batches);
      (res.domain_conflicts || []).forEach((c) => toast(`Domain ${c.domain || c} belongs to another company`, null, true));
      go('#/org/' + res.org_id);
    },
  });
}

export function newPerson({ org = null } = {}) {
  const name = h('input', { class: 'input', type: 'text', placeholder: 'Full name' });
  const email = h('input', { class: 'input', type: 'email', placeholder: 'name@company.com' });
  const title = h('input', { class: 'input', type: 'text', placeholder: 'e.g. CEO' });
  const role = h('input', { class: 'input', type: 'text', placeholder: 'e.g. partner, board' });
  const orgPicker = typeahead({ recordType: 'org', placeholder: 'Company', value: org });
  modal('New person', h('div', { class: 'stack' },
    h('div', { class: 'field-row' }, field('Name', name), field('Email', email)),
    h('div', { class: 'field-row' }, field('Title', title), field('Role at the company', role)),
    field('Company', orgPicker)), {
    submit: 'Create person', onSubmit: async () => {
      if (!name.value.trim() && !email.value.trim()) throw new Error('Give a name or an email.');
      const args = {};
      if (name.value.trim()) args.full_name = name.value.trim();
      if (email.value.trim()) args.emails = [email.value.trim()];
      if (title.value.trim()) args.title = title.value.trim();
      const o = orgPicker.value();
      if (o) { args.org_id = o.id; if (role.value.trim()) args.role = role.value.trim(); }
      const res = await api('crm_upsert_person', args);
      toast(res.created ? 'Person created' : 'Matched an existing person; updated', [res.batch_id]);
      if (res.review && res.review.length) toast('A possible duplicate went to the review queue');
      go('#/person/' + res.person_id);
    },
  });
}

export function newOpportunity({ org = null } = {}) {
  const orgPicker = typeahead({ recordType: 'org', placeholder: 'Company', value: org });
  const offer = select(enums().offers, enums().offers[0]);
  const stage = select(enums().opp_stages.filter((s) => s !== 'won' && s !== 'lost'), 'identified');
  const value = h('input', { class: 'input', type: 'number', min: 0, step: 500, placeholder: 'USD' });
  const source = select([['', '—'], ...enums().opp_sources.map((s) => [s, label(s)])], '');
  const notes = h('textarea', { class: 'textarea', placeholder: 'Notes' });
  modal('New opportunity', h('div', { class: 'stack' },
    field('Company', orgPicker), h('div', { class: 'field-row' }, field('Offer', offer), field('Stage', stage)),
    h('div', { class: 'field-row' }, field('Value', value), field('Source', source)), field('Notes', notes)), {
    submit: 'Create opportunity', onSubmit: async () => {
      const o = orgPicker.value();
      if (!o) throw new Error('Choose a company.');
      const args = { org_id: o.id, offer: offer.value, stage: stage.value };
      if (value.value !== '') args.value = Number(value.value);
      if (source.value) args.source = source.value;
      if (notes.value.trim()) args.notes = notes.value.trim();
      await act('crm_set_opportunity', args, `${label(offer.value)} opportunity opened`);
    },
  });
}

export function addConflict(org) {
  const kind = select(enums().conflict_kinds, 'diligence_target');
  const against = typeahead({ recordType: 'org', placeholder: 'Competes with (portfolio company)' });
  const blocks = select([['outreach', 'Outreach'], ['offers', 'Offers'], ['all', 'Everything']], 'outreach');
  const until = h('input', { class: 'input', type: 'date' });
  const note = h('input', { class: 'input', type: 'text', placeholder: 'Note' });
  modal(`Add a conflict on ${org.name}`, h('div', { class: 'stack' },
    h('div', { class: 'field-row' }, field('Kind', kind), field('Blocks', blocks)),
    field('Against', against), h('div', { class: 'field-row' }, field('Until', until), field('Note', note))), {
    submit: 'Add conflict', onSubmit: async () => {
      const args = { org_id: org.id, kind: kind.value, blocks: blocks.value };
      const a = against.value();
      if (a) args.against_org_id = a.id;
      if (until.value) args.until = until.value;
      if (note.value.trim()) args.note = note.value.trim();
      await act('crm_set_conflict', args, 'Conflict added');
    },
  });
}

export function addAffiliation(person) {
  const orgPicker = typeahead({ recordType: 'org', placeholder: 'Company' });
  const role = h('input', { class: 'input', type: 'text', placeholder: 'e.g. partner, CEO, board' });
  const primary = h('input', { type: 'checkbox', checked: true });
  modal(`Add ${person.name || 'this person'} to a company`, h('div', { class: 'stack' },
    field('Company', orgPicker), field('Role', role),
    h('label', { class: 'check' }, primary, 'Their main company')), {
    submit: 'Add', onSubmit: async () => {
      const o = orgPicker.value();
      if (!o) throw new Error('Choose a company.');
      const args = { person_id: person.id, org_id: o.id, is_primary: primary.checked };
      if (role.value.trim()) args.role = role.value.trim();
      await act('crm_upsert_person', args, `Added to ${o.name}`);
    },
  });
}

// Tags are added to; removing one clears them and adds the rest back (two batches, one undo).
export async function setTags(tool, target, remaining, message) {
  try {
    const first = await api(tool, { ...target, clear: ['tags'] });
    const batches = [first.batch_id];
    if (remaining.length) batches.push((await api(tool, { ...target, tags: remaining })).batch_id);
    toast(message, batches);
  } catch (e) {
    toast(e.message, null, true);
  }
  if (state.refresh) await state.refresh();
}

export async function undoWithForce(batchId) {
  try {
    await api('crm_undo', { batch_id: batchId });
    toast('Undone');
    if (state.refresh) await state.refresh();
  } catch (e) {
    modal('Undo anyway?', h('p', null, e.message, ' Undoing it anyway puts back the values from before this change, over the later edits.'), {
      submit: 'Undo anyway', danger: true, onSubmit: async () => {
        await api('crm_undo', { batch_id: batchId, force: true });
        toast('Undone');
        if (state.refresh) await state.refresh();
      },
    });
  }
}

export { undoBatches };
