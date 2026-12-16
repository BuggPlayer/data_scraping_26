/* LeadForge shared helpers + the leads table component. */
const $ = (s, r = document) => r.querySelector(s);
const $$ = (s, r = document) => [...r.querySelectorAll(s)];
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));

async function api(url, opts = {}) {
  opts = Object.assign({}, opts);
  if (opts.json !== undefined) {
    opts.method = opts.method || 'POST';
    opts.headers = Object.assign({'Content-Type': 'application/json'}, opts.headers);
    opts.body = JSON.stringify(opts.json);
  }
  const res = await fetch(url, opts);
  let data = null;
  try { data = await res.json(); } catch (e) {}
  if (!res.ok) { const err = new Error((data && data.error) || `Request failed (${res.status})`); err.status = res.status; err.data = data; throw err; }
  return data;
}

function toast(msg, kind = '') {
  let box = $('.toasts'); if (!box) { box = document.createElement('div'); box.className = 'toasts'; document.body.appendChild(box); }
  const t = document.createElement('div'); t.className = 'toast ' + kind; t.textContent = msg; box.appendChild(t);
  setTimeout(() => t.remove(), kind === 'bad' ? 7000 : 3500);
}
const fail = e => toast(e.message || String(e), 'bad');

function parseTs(ts) { if (!ts) return null; const d = new Date(String(ts).replace(' ', 'T') + (/[zZ]|[+-]\d\d:?\d\d$/.test(ts) ? '' : 'Z')); return isNaN(d) ? null : d; }
function ago(ts) {
  const d = parseTs(ts); if (!d) return '—';
  const s = Math.max(0, (Date.now() - d) / 1000);
  if (s < 90) return 'just now'; if (s < 3600) return Math.round(s / 60) + ' min ago';
  if (s < 86400) return Math.round(s / 3600) + ' h ago';
  const days = Math.round(s / 86400); return days === 1 ? 'yesterday' : days < 60 ? days + ' days ago' : Math.round(days / 30) + ' months ago';
}
function dateStr(ts) { const d = parseTs(ts); return d ? d.toLocaleDateString(undefined, {day: 'numeric', month: 'short', year: 'numeric'}) : '—'; }
function ageBadge(o) {
  if (!o || !o.last_run_at && !o.created_at && !o.finished_at && o.age_days == null) return '<span class="badge">No data yet</span>';
  const label = {fresh: 'Fresh', aging: 'Aging', stale: 'Stale'}[o.freshness] || '';
  const days = o.age_days == null ? '' : (o.age_days === 0 ? 'today' : o.age_days + 'd old');
  return `<span class="badge ${o.freshness}" title="Data age: fresh under 7 days, aging under 30, stale after that"><span class="dot"></span>${label} · ${days}</span>`;
}
const SRC = {google_maps: ['Google', 'info'], openstreetmap: ['OpenStreetMap', ''], indiamart: ['IndiaMART', 'warn'], web: ['Web', 'good'], apollo: ['Apollo', '']};
const srcBadge = s => { const m = SRC[s] || [s || '—', '']; return `<span class="badge ${m[1]}">${esc(m[0])}</span>`; };
const qualBadge = (q, n) => q ? `<span class="badge ${q.toLowerCase()}">${esc(q)}${n != null ? ' · ' + n : ''}</span>` : '';
const num = n => Number(n || 0).toLocaleString();

function modal({title, body, foot = '', wide = false}) {
  const ov = document.createElement('div'); ov.className = 'overlay';
  ov.innerHTML = `<div class="modal" ${wide ? 'style="max-width:820px"' : ''}><div class="modal-head"><h2>${esc(title)}</h2><button class="btn ghost sm" data-x>✕</button></div><div class="modal-body">${body}</div>${foot ? `<div class="modal-foot">${foot}</div>` : ''}</div>`;
  const close = () => ov.remove();
  ov.addEventListener('mousedown', e => { if (e.target === ov) close(); });
  $('[data-x]', ov).onclick = close; document.body.appendChild(ov);
  return {el: ov, close};
}

/* Tag / keyword input. Returns {get, set, add}. */
function tagInput(root, {initial = [], placeholder = 'Type and press Enter', onChange = () => {}, splitOnComma = true} = {}) {
  let items = [...initial];
  root.classList.add('tagbox');
  const input = document.createElement('input'); input.placeholder = placeholder;
  const render = () => {
    $$('.chip', root).forEach(c => c.remove());
    items.forEach((t, i) => {
      const c = document.createElement('span'); c.className = 'chip';
      c.innerHTML = `${esc(t)}<button type="button" aria-label="remove">×</button>`;
      $('button', c).onclick = () => { items.splice(i, 1); render(); onChange(items); };
      root.insertBefore(c, input);
    });
  };
  const add = v => { v = v.trim(); if (v && !items.some(x => x.toLowerCase() === v.toLowerCase())) { items.push(v); render(); onChange(items); } };
  input.addEventListener('keydown', e => {
    if (e.key === 'Enter' || (splitOnComma && e.key === ',')) { e.preventDefault(); add(input.value); input.value = ''; }
    else if (e.key === 'Backspace' && !input.value && items.length) { items.pop(); render(); onChange(items); }
  });
  input.addEventListener('paste', e => { const t = (e.clipboardData || window.clipboardData).getData('text'); if (/[\n,]/.test(t)) { e.preventDefault(); t.split(/[\n,]/).forEach(add); } });
  input.addEventListener('blur', () => { add(input.value); input.value = ''; });
  root.appendChild(input); root.addEventListener('click', () => input.focus()); render();
  return {get: () => [...items], set: v => { items = [...v]; render(); onChange(items); }, add};
}

/* ------------------------------------------------------------------ LeadsTable */
class LeadsTable {
  constructor(root, {campaignId = null, batchId = '', showCampaign = false} = {}) {
    Object.assign(this, {root, campaignId, batchId, showCampaign, page: 1, limit: 50, sort: 'lead_score', dir: 'desc', selected: new Set(), items: [], total: 0, meta: null, timer: null});
    this.q = {q: '', qualification: '', source: '', call_status: '', has: '', industry: new URLSearchParams(location.search).get('industry') || ''};
    this.build(); this.load();
  }
  build() {
    this.root.innerHTML = `
      <div class="toolbar">
        <input type="search" placeholder="Search name, email, phone, website…" data-f="q">
        <select data-f="qualification"><option value="">All scores</option><option>Hot</option><option>Warm</option><option>Cold</option><option>Unverified</option></select>
        <select data-f="source"><option value="">All sources</option><option value="google_maps">Google</option><option value="openstreetmap">OpenStreetMap</option><option value="indiamart">IndiaMART</option><option value="web">Web</option></select>
        <select data-f="call_status"><option value="">Any call status</option></select>
        <select data-f="industry"><option value="">All industries</option></select>
        <select data-f="has"><option value="">Any contact info</option><option value="email">Has email</option><option value="phone">Has phone</option></select>
        ${this.showCampaign ? '<select data-f="campaign"><option value="">All campaigns</option></select>' : ''}
        <span class="grow"></span>
        <div class="row gap-s" style="position:relative"><button class="btn sm" data-export>⬇ Export</button></div>
      </div>
      <div class="bulkbar hidden" data-bulk>
        <b data-count></b>
        <select data-bulk-call><option value="">Set call status…</option></select>
        <button class="btn sm" data-bulk-ai>✨ Write openers</button>
        <button class="btn sm" data-bulk-move>Move to campaign…</button>
        <button class="btn sm danger" data-bulk-dnc>Mark do-not-contact</button>
        <button class="btn sm ghost" data-bulk-clear>Clear</button>
      </div>
      <div class="table-wrap"><table><thead><tr>
        <th style="width:34px"><input type="checkbox" data-all></th>
        <th class="sortable" data-s="business_name">Business</th><th>Contact</th>
        <th class="sortable" data-s="lead_score">Score / AI fit</th><th class="sortable" data-s="source">Source</th>
        <th class="sortable" data-s="call_status">Status</th><th class="sortable" data-s="created_at">Added</th>
      </tr></thead><tbody data-body></tbody></table></div>
      <div class="pager"><span data-info></span><div class="row gap-s"><button class="btn sm" data-prev>← Prev</button><button class="btn sm" data-next>Next →</button></div></div>`;
    const r = this.root;
    $$('[data-f]', r).forEach(el => el.addEventListener(el.tagName === 'INPUT' ? 'input' : 'change', () => {
      this.q[el.dataset.f] = el.value; if (el.dataset.f === 'campaign') this.campaignId = el.value || null;
      clearTimeout(this.timer); this.timer = setTimeout(() => { this.page = 1; this.load(); }, el.tagName === 'INPUT' ? 280 : 0);
    }));
    $$('th.sortable', r).forEach(th => th.onclick = () => { const s = th.dataset.s; this.dir = (this.sort === s && this.dir === 'desc') ? 'asc' : 'desc'; this.sort = s; this.load(); });
    $('[data-prev]', r).onclick = () => { if (this.page > 1) { this.page--; this.load(); } };
    $('[data-next]', r).onclick = () => { if (this.page * this.limit < this.total) { this.page++; this.load(); } };
    $('[data-all]', r).onchange = e => { this.items.forEach(l => e.target.checked ? this.selected.add(l.id) : this.selected.delete(l.id)); this.paint(); };
    $('[data-bulk-clear]', r).onclick = () => { this.selected.clear(); this.paint(); };
    $('[data-bulk-dnc]', r).onclick = () => this.bulk('dnc', 'Marked by bulk action', `Mark ${this.selected.size} leads as do-not-contact? They are excluded from every export.`);
    $('[data-bulk-call]', r).onchange = e => { if (e.target.value) this.bulk('call_status', e.target.value); e.target.value = ''; };
    $('[data-bulk-move]', r).onclick = () => this.moveDialog();
    $('[data-bulk-ai]', r).onclick = async () => { try { const d = await api('/api/ai/openers', {json: {ids: [...this.selected]}}); toast(`Writing ${d.leads} openers in the background…`, 'good'); this.selected.clear(); this.paint(); } catch (e) { fail(e); } };
    $('[data-export]', r).onclick = e => this.exportMenu(e.currentTarget);
    api('/api/meta').then(m => {
      this.meta = m;
      const opts = m.call_statuses.map(s => `<option value="${s}">${s.replace(/_/g, ' ')}</option>`).join('');
      $('[data-f=call_status]', r).insertAdjacentHTML('beforeend', opts);
      $('[data-bulk-call]', r).insertAdjacentHTML('beforeend', opts);
      const isel = $('[data-f=industry]', r); isel.insertAdjacentHTML('beforeend', m.industries.map(i => `<option value="${i.key}">${esc(i.label)}</option>`).join('')); isel.value = this.q.industry;
    });
    if (this.showCampaign) api('/api/campaigns').then(cs => { const sel = $('[data-f=campaign]', r); cs.forEach(c => sel.insertAdjacentHTML('beforeend', `<option value="${c.id}">${esc(c.name)}</option>`)); });
  }
  params() {
    const p = new URLSearchParams({page: this.page, limit: this.limit, sort: this.sort, dir: this.dir});
    if (this.q.q) p.set('q', this.q.q); if (this.q.qualification) p.set('status', this.q.qualification);
    if (this.q.industry) p.set('industry', this.q.industry);
    if (this.q.source) p.set('source', this.q.source); if (this.q.call_status) p.set('call_status', this.q.call_status);
    if (this.q.has === 'email') p.set('has_email', 1); if (this.q.has === 'phone') p.set('has_phone', 1);
    if (this.campaignId) p.set('campaign_id', this.campaignId); if (this.batchId) p.set('batch_id', this.batchId);
    return p;
  }
  async load() {
    try { const d = await api('/api/leads?' + this.params()); this.items = d.items; this.total = d.total; this.paint(); } catch (e) { fail(e); }
  }
  paint() {
    const r = this.root, body = $('[data-body]', r);
    $$('th.sortable', r).forEach(th => th.textContent = th.textContent.replace(/ [↑↓]$/, '') + (th.dataset.s === this.sort ? (this.dir === 'asc' ? ' ↑' : ' ↓') : ''));
    if (!this.items.length) {
      body.innerHTML = `<tr><td colspan="7"><div class="empty"><h3>No leads match</h3>Adjust the filters, or run a search to collect some.</div></td></tr>`;
    } else body.innerHTML = this.items.map(l => `<tr class="click" data-id="${l.id}">
      <td><input type="checkbox" data-sel ${this.selected.has(l.id) ? 'checked' : ''}></td>
      <td class="name"><b>${esc(l.business_name)} ${l.do_not_contact ? '<span class="badge bad">DNC</span>' : ''}</b><span>${esc([l.category, l.locality, (this.meta && this.meta.industries.find(i => i.key === l.industry) || {}).label].filter(Boolean).join(' · '))}</span></td>
      <td>${l.phone ? `<a href="tel:${esc(l.phone)}" data-stop>${esc(l.phone)}</a>` : '<span class="faint">no phone</span>'}<br>
          ${l.email ? `<a href="mailto:${esc(l.email)}" data-stop class="small">${esc(l.email)}</a>` : '<span class="faint small">no email</span>'}
          ${l.website ? ` <a href="${esc(l.website)}" target="_blank" rel="noopener" data-stop class="small">↗ site</a>` : ''}</td>
      <td>${qualBadge(l.qualification, l.lead_score)}${l.ai_fit != null ? `<div class="small muted" title="${esc(l.ai_reason || '')}">✨ fit ${l.ai_fit}</div>` : ''}</td><td>${srcBadge(l.source)}</td>
      <td><span class="badge ${l.call_status && l.call_status !== 'not_called' ? 'info' : ''}">${esc((l.call_status || 'not_called').replace(/_/g, ' '))}</span></td>
      <td class="muted nowrap">${ago(l.created_at)}</td></tr>`).join('');
    $$('tr[data-id]', body).forEach(tr => {
      const id = +tr.dataset.id;
      $('[data-sel]', tr).onclick = e => { e.stopPropagation(); e.target.checked ? this.selected.add(id) : this.selected.delete(id); this.paint(); };
      $$('[data-stop]', tr).forEach(a => a.onclick = e => e.stopPropagation());
      tr.onclick = () => this.open(this.items.find(x => x.id === id));
    });
    const from = this.total ? (this.page - 1) * this.limit + 1 : 0, to = Math.min(this.page * this.limit, this.total);
    $('[data-info]', r).textContent = `${from}–${to} of ${num(this.total)} leads`;
    $('[data-prev]', r).disabled = this.page <= 1; $('[data-next]', r).disabled = this.page * this.limit >= this.total;
    const n = this.selected.size; $('[data-bulk]', r).classList.toggle('hidden', !n); $('[data-count]', r).textContent = `${n} selected`;
    $('[data-all]', r).checked = this.items.length > 0 && this.items.every(l => this.selected.has(l.id));
  }
  async bulk(action, value, confirmMsg) {
    if (confirmMsg && !confirm(confirmMsg)) return;
    try { const d = await api('/api/leads/bulk', {json: {ids: [...this.selected], action, value}}); toast(`Updated ${d.updated} leads`, 'good'); this.selected.clear(); this.load(); } catch (e) { fail(e); }
  }
  async moveDialog() {
    const cs = await api('/api/campaigns');
    const m = modal({title: `Move ${this.selected.size} leads`, body: `<label class="field">Destination campaign</label><select id="mv" style="width:100%">${cs.map(c => `<option value="${c.id}">${esc(c.name)}</option>`).join('')}</select>`,
      foot: '<button class="btn" data-c>Cancel</button><button class="btn primary" data-ok>Move</button>'});
    $('[data-c]', m.el).onclick = m.close; $('[data-ok]', m.el).onclick = () => { const v = $('#mv', m.el).value; m.close(); this.bulk('move', v); };
  }
  exportMenu(btn) {
    const base = this.campaignId ? `campaign=${this.campaignId}` : (this.batchId ? `batches=${encodeURIComponent(this.batchId)}` : '');
    const link = (kind, fmt) => `/export/${kind}?format=${fmt}${base ? '&' + base : ''}`;
    const m = modal({title: 'Export leads', body: `<p class="muted" style="margin-top:0">Leads marked do-not-contact or on your suppression list are always left out.</p>
      <table><tbody>${[['all', 'All leads'], ['calls', 'Call list (has phone)'], ['emails', 'Email list (has email)']].map(([k, n]) =>
        `<tr><td><b>${n}</b></td><td style="text-align:right">${['xlsx', 'csv', 'json'].map(f => `<a class="btn sm" href="${link(k, f)}">${f.toUpperCase()}</a>`).join(' ')}</td></tr>`).join('')}</tbody></table>`});
  }
  open(l) {
    const d = document.createElement('div'); d.className = 'drawer';
    const statuses = (this.meta ? this.meta.call_statuses : []).map(s => `<option value="${s}" ${l.call_status === s ? 'selected' : ''}>${s.replace(/_/g, ' ')}</option>`).join('');
    const estatuses = (this.meta ? this.meta.email_statuses : []).map(s => `<option value="${s}" ${l.email_status === s ? 'selected' : ''}>${s.replace(/_/g, ' ')}</option>`).join('');
    d.innerHTML = `<div class="row spread" style="margin-bottom:14px"><h2>${esc(l.business_name)}</h2><button class="btn ghost sm" data-x>✕</button></div>
      <div class="row wrap gap-s" style="margin-bottom:16px">${qualBadge(l.qualification, l.lead_score)} ${srcBadge(l.source)} ${l.email_verified ? `<span class="badge">email: ${esc(l.email_verified)}</span>` : ''}</div>
      ${l.ai_fit != null ? `<div class="notice info" style="margin-bottom:14px">✨ <div><b>AI fit: ${l.ai_fit}/100</b><br>${esc(l.ai_reason || '')}</div></div>` : ''}
      <dl class="kv"><dt>Category</dt><dd>${esc(l.category) || '—'}</dd><dt>Location</dt><dd>${esc([l.address, l.locality, l.country].filter(Boolean).join(', ')) || '—'}</dd>
        <dt>Phone</dt><dd>${l.phone ? `<a href="tel:${esc(l.phone)}">${esc(l.phone)}</a>` : '—'}</dd><dt>Email</dt><dd>${l.email ? `<a href="mailto:${esc(l.email)}">${esc(l.email)}</a>` : '—'}</dd>
        <dt>Website</dt><dd>${l.website ? `<a href="${esc(l.website)}" target="_blank" rel="noopener">${esc(l.website)}</a>` : '—'}</dd>
        <dt>Rating</dt><dd>${l.rating != null ? l.rating + ' (' + (l.reviews || 0) + ' reviews)' : '—'}</dd><dt>Added</dt><dd>${dateStr(l.created_at)} (${ago(l.created_at)})</dd></dl>
      <hr style="border:0;border-top:1px solid var(--border);margin:18px 0">
      <div class="field-group"><label class="field">Call status</label><select data-call>${statuses}</select></div>
      <div class="field-group"><label class="field">Call notes</label><textarea data-notes placeholder="What happened on the call?">${esc(l.call_notes || '')}</textarea><button class="btn sm" style="margin-top:8px" data-save>Save status &amp; notes</button></div>
      <div class="field-group"><label class="field">Email status</label><select data-email>${estatuses}</select></div>
      <div class="field-group"><label class="field">AI opener</label><div class="muted small" data-pitch style="white-space:pre-wrap;margin-bottom:8px">${esc(l.ai_pitch || 'Not generated yet.')}</div>
        <button class="btn sm" data-gen>✨ ${l.ai_pitch ? 'Regenerate' : 'Generate'} opener</button><div class="hint">Uses local Ollama and this campaign's prompt.</div></div>
      <label class="row"><input type="checkbox" data-dnc ${l.do_not_contact ? 'checked' : ''}> <b>Do not contact</b></label>
      <div class="hint">Tick when someone asks to stop. They are removed from all exports.</div>`;
    document.body.appendChild(d);
    const close = () => { d.remove(); document.removeEventListener('keydown', esc_); }, esc_ = e => e.key === 'Escape' && close();
    document.addEventListener('keydown', esc_); $('[data-x]', d).onclick = close;
    const post = body => api(`/api/leads/${l.id}/status`, {json: body});
    $('[data-save]', d).onclick = async () => { try { await post({call_status: $('[data-call]', d).value, call_notes: $('[data-notes]', d).value}); toast('Saved', 'good'); this.load(); } catch (e) { fail(e); } };
    $('[data-email]', d).onchange = async e => { try { await post({email_status: e.target.value}); toast('Saved', 'good'); this.load(); } catch (er) { fail(er); } };
    $('[data-dnc]', d).onchange = async e => { try { await post({do_not_contact: e.target.checked, reason: 'Set from dashboard'}); toast(e.target.checked ? 'Marked do-not-contact' : 'Contact allowed again', 'good'); this.load(); } catch (er) { fail(er); e.target.checked = !e.target.checked; } };
    $('[data-gen]', d).onclick = async e => { e.target.disabled = true; e.target.textContent = 'Writing…'; try { const r = await api(`/api/leads/${l.id}/generate-pitch`, {method: 'POST'}); $('[data-pitch]', d).textContent = r.pitch; l.ai_pitch = r.pitch; } catch (er) { fail(er); } e.target.disabled = false; e.target.textContent = '✨ Regenerate opener'; };
  }
}


/* ------------------------------------------------------------------ progress view */
const STAGES = [['search', 'Searching', '1'], ['enrich', 'Saving leads', '2'], ['ai', 'AI rating', '3'], ['done', 'Done', '✓']];
function fmtElapsed(startedEpoch) {
  if (!startedEpoch) return '';
  const s = Math.max(0, Math.round(Date.now() / 1000 - startedEpoch)), m = Math.floor(s / 60);
  return m ? `${m}m ${String(s % 60).padStart(2, '0')}s` : `${s}s`;
}
/* Renders a clear, live progress panel from a /progress snapshot. Safe to call every 1-2 seconds. */
function etaText(p) {
  if (!p.started || p.stage !== 'search' || !p.searches_total || !p.searches_done) return '';
  const el = Date.now() / 1000 - p.started, left = el / p.searches_done * (p.searches_total - p.searches_done);
  if (!isFinite(left) || left < 5) return '';
  const m = Math.round(left / 60);
  return m >= 1 ? `about ${m} min left for searching` : 'under a minute left for searching';
}
function renderProgress(box, p, {title = 'Working…', onStop = null} = {}) {
  const pct = Math.max(0, Math.min(100, p.percent || 0));
  const staged = !!p.stage;
  let steps = STAGES.filter(s => s[0] !== 'ai' || p.ai_enabled !== false);
  const cur = steps.findIndex(s => s[0] === p.stage);
  const stepper = staged ? `<div class="stepper">${steps.map((s, i) => {
    const cls = i < cur ? 'done' : i === cur ? 'active' : '';
    return `<div class="st ${cls}"><i>${i < cur ? '✓' : s[2]}</i>${s[1]}</div>`;
  }).join('')}</div>` : '';
  const counters = [];
  if (p.searches_total) counters.push(['', `${Math.min(p.searches_done || 0, p.searches_total)} / ${p.searches_total}`, 'Searches done']);
  if (p.found != null && staged) counters.push(['', num(p.found), 'Businesses found']);
  if (p.new != null && p.stage !== 'search' && staged) counters.push(['good', num(p.new), 'New leads']);
  if (p.dup != null && p.stage !== 'search' && staged) counters.push(['warn', num(p.dup), 'Duplicates skipped']);
  if (p.ai_total) counters.push(['', `${p.ai_done || 0} / ${p.ai_total}`, 'Leads AI-rated']);
  box.innerHTML = `<div class="prog">
    <div class="prog-head"><span class="spinner"></span><h2>${esc(title)}</h2><span class="muted small" title="Time running">⏱ ${fmtElapsed(p.started)}${etaText(p) ? ' · ' + etaText(p) : ''}</span><div class="prog-pct">${pct}%</div></div>
    ${stepper}
    <div class="bar fat live"><i style="width:${Math.max(pct, 3)}%"></i></div>
    ${counters.length ? `<div class="counters">${counters.map(([c, v, l]) => `<div class="counter ${c}"><b>${v}</b><span>${l}</span></div>`).join('')}</div>` : ''}
    <div class="prog-msg"><span>${esc(p.message || 'Starting…')}</span></div>
    ${onStop ? '<div><button class="btn danger sm" data-stop>Stop</button></div>' : ''}</div>`;
  const stop = box.querySelector('[data-stop]'); if (stop) stop.onclick = onStop;
}

/* ------------------------------------------------------------------ Google quota bar */
async function renderQuota(el) {
  try {
    const u = await api('/api/usage'), cfg = u.limits || {};
    const sTot = cfg.text_search || 5000, dTot = cfg.details || 5000;
    const sL = u.text_search_free_remaining, dL = u.details_free_remaining;
    const q = (label, left, tot) => `<div class="q ${left <= 0 ? 'out' : left / tot < 0.2 ? 'low' : ''}"><div class="bar"><i style="width:${Math.max(0, Math.min(100, 100 * left / tot))}%"></i></div><span><b>${num(left)}</b> ${label}</span></div>`;
    el.innerHTML = `<span class="lbl">📊 Google quota</span>${q('searches', sL, sTot)}${q('detail lookups', dL, dTot)}<span class="note">free left this month (${esc(u.month)}) · resets on the 1st</span>`;
  } catch (e) { el.remove(); }
}
window.refreshQuota = () => { const el = document.getElementById('quota'); if (el) renderQuota(el); };
