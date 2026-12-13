// rFlow – the five-screen dashboard.
//
// A thin layer over the same API app.js already uses. app.js keeps every
// original screen and its handlers; this file only decides what the navigation
// shows, and draws the simple daily workflow on top of the existing endpoints.
// Nothing here writes campaign logic, follows up on its own, or bypasses the
// approval queue.

const RF_STATUS = {
  new: ['Nový', 'active'], queued: ['Ve frontě', 'active'],
  contacted: ['Kontaktován', 'active'], replied: ['Odpověděl', 'good'],
  interested: ['Má zájem', 'good'], meeting: ['Schůzka', 'note'],
  closed_won: ['Vyhráno', 'good'], closed_lost: ['Ztraceno', 'idle'],
  lost: ['Ztraceno', 'idle'], opted_out: ['Odhlášen', 'bad'],
  bounced: ['Nedoručeno', 'bad'], not_interested: ['Nemá zájem', 'bad'],
  draft: ['Koncept', 'waiting'], active: ['Aktivní', 'good'],
  paused: ['Pozastavená', 'bad'], completed: ['Dokončená', 'idle'],
  failed: ['Selhala', 'bad'], open: ['Otevřená', 'active'],
  closed: ['Uzavřená', 'idle'], needs_human: ['Čeká na vás', 'waiting'],
  awaiting_reply: ['Čeká na odpověď', 'active'],
  pending_review: ['Ke schválení', 'waiting'], approved: ['Naplánováno', 'active'],
  sending: ['Odesílá se', 'active'], sent: ['Odesláno', 'good'],
  rejected: ['Zamítnuto', 'idle'], cancelled: ['Zrušeno', 'idle'],
  verified: ['Ověřená', 'good'], risky: ['Catch-all', 'waiting'],
  guess: ['Neověřená', 'idle'], invalid: ['Neplatná', 'bad'],
};

function rfBadge(status) {
  const hit = own(RF_STATUS, String(status || '').toLowerCase());
  const label = hit ? hit[0] : (status || '—');
  const tone = hit ? hit[1] : 'idle';
  return '<span class="badge t-' + tone + '">' + escHtml(label) + '</span>';
}

function rfWhen(value) {
  const t = parseTs(value);
  if (isNaN(t)) return escHtml(value || '');
  return new Date(t).toLocaleString('cs-CZ',
    {day: 'numeric', month: 'numeric', hour: '2-digit', minute: '2-digit'});
}

const RF_AGENTS = {
  scout: 'Vyhledávání firem',
  writer: 'Psaní e-mailů',
  sender: 'Odesílání e-mailů',
  handler: 'Zpracování odpovědí',
  analyst: 'Analýza',
  operator: 'Ruční zásah',
  dashboard: 'Ruční zásah',
  main: 'Automatická činnost',
};

function rfAgentLabel(agent) {
  return own(RF_AGENTS, String(agent || '').toLowerCase()) || 'Automatická činnost';
}

function rfDate(value) {
  const t = parseTs(value);
  if (isNaN(t)) return '—';
  return new Date(t).toLocaleDateString('cs-CZ', {day: 'numeric', month: 'numeric', year: 'numeric'});
}

function rfPerson(p) {
  return [p && p.first_name, p && p.last_name].filter(Boolean).join(' ') || (p && p.email) || 'Bez jména';
}

function rfInboxPlural(n) {
  if (Number(n) === 1) return 'schránka';
  if (Number(n) >= 2 && Number(n) <= 4) return 'schránky';
  return 'schránek';
}

function rfPlural(n, one, few, many) {
  const count = Number(n) || 0;
  if (count === 1) return one;
  if (count >= 2 && count <= 4) return few;
  return many;
}

// ── Navigation ──

const RF_TABS = {
  prehled: loadPrehled,
  firmy: loadFirmy,
  kampane: loadKampane,
  konverzace: loadKonverzace,
  settings: loadNastaveni,
};

const _rfOriginalLoad = loadCurrentTab;
loadCurrentTab = function () {
  const loader = own(RF_TABS, currentTab);
  if (loader) loader();
  else _rfOriginalLoad();
};

function rflowTab(id, btn) {
  currentTab = id;
  document.querySelectorAll('.section').forEach(s => s.classList.remove('active'));
  document.querySelectorAll('nav button').forEach(b => b.classList.remove('active'));
  const section = document.getElementById(id);
  if (section) section.classList.add('active');
  if (btn) btn.classList.add('active');
  else {
    document.querySelectorAll('nav button').forEach(b => {
      if (String(b.getAttribute('onclick') || '').includes("'" + id + "'")) b.classList.add('active');
    });
  }
  loadCurrentTab();
}

function loadNastaveni() {
  loadSettings();
  loadSendingModeCard();
  loadInboxes();
}

// ── Přehled ──

async function loadPrehled() {
  const el = document.getElementById('prehled-body');
  if (!el) return;
  const data = await api('/api/overview');
  if (!data || data.error) { el.innerHTML = offlineState(); return; }

  navCount('nav-firmy', data.contacts || 0);
  navCount('nav-kampane', (data.outbox || {}).awaiting_approval || 0);
  navCount('nav-konverzace', data.replies || 0);
  navCount('nav-prehled', 0);

  const running = (data.campaigns || {}).running || 0;
  const total = (data.campaigns || {}).total || 0;
  const paused = !!data.sending_paused;
  const awaiting = (data.outbox || {}).awaiting_approval || 0;
  const scheduled = (data.outbox || {}).scheduled || 0;

  const stateLine = paused
    ? 'Odesílání je pozastavené.' + (data.sending_paused_reason ? ' Důvod: ' + escHtml(data.sending_paused_reason) + '.' : '')
    : running
      ? 'Odesílání běží, ' + running + ' ' + rfPlural(running, 'aktivní kampaň', 'aktivní kampaně', 'aktivních kampaní') + '.'
      : total
        ? 'Kampaně čekají na spuštění.'
        : 'Zatím není žádná kampaň.';

  const action = paused
    ? '<button class="btn btn-primary" onclick="rfSending(\'resume\')">Spustit odesílání</button>'
    : '<button class="btn btn-secondary" onclick="rfSending(\'pause\')">Pozastavit odesílání</button>';

  const kpis = [
    ['Firmy', data.companies, 'firem celkem'],
    ['Kontakty', data.contacts, 'lidí k oslovení'],
    ['Odeslané e-maily', data.emails_sent, 'odesláno z vašich schránek'],
    ['Odpovědi', data.replies, 'kontaktů odpovědělo'],
    ['Pozitivní odpovědi', data.positive_replies, 'mají zájem nebo chtějí schůzku'],
    ['Ke schválení', awaiting, 'e-mailů čeká na vás'],
  ];

  const last = data.last_activity;
  const lastText = last
    ? (escHtml(rfAgentLabel(last.agent)) + ' <span class="muted">· ' + rfWhen(last.created_at) + '</span>')
    : 'Zatím žádná aktivita.';

  el.innerHTML =
    '<div class="card rf-state">' +
      '<div>' +
        '<div class="rf-state-label">Stav odesílání</div>' +
        '<div class="rf-state-line"><span class="status-dot ' + (paused ? 'offline' : 'running') + '"></span>' +
          escHtml(stateLine) + '</div>' +
        '<div class="muted">' +
          (scheduled ? scheduled + ' ' + rfPlural(scheduled, 'e-mail naplánován', 'e-maily naplánovány', 'e-mailů naplánováno') + ' k odeslání.' : 'Nic naplánovaného k odeslání.') +
        '</div>' +
      '</div>' +
      '<div class="rf-state-actions">' +
        action +
        '<button class="btn btn-ghost" onclick="rflowTab(\'kampane\')">Kampaně</button>' +
      '</div>' +
    '</div>' +
    '<div class="kpis">' + kpis.map(([label, value, note]) =>
      '<div class="kpi"><div class="kpi-label">' + escHtml(label) + '</div>' +
      '<div class="kpi-main"><span class="kpi-value' + (value ? '' : ' zero') + '">' + Number(value || 0) + '</span></div>' +
      '<div class="kpi-note">' + escHtml(note) + '</div></div>').join('') + '</div>' +
    '<div class="card"><div class="kpi-label">Poslední aktivita</div>' +
      '<div class="rf-last">' + lastText + '</div></div>';
}

async function rfSending(action) {
  const data = await api('/api/sending/' + action, {method: 'POST'});
  if (data && data.success) {
    showToast(action === 'pause' ? 'Odesílání je pozastavené.' : 'Odesílání je spuštěné.', 'success');
  } else {
    showToast(failMsg(data, 'Změnu se nepodařilo uložit.'), 'error');
  }
  loadPrehled();
  if (currentTab === 'kampane') loadKampane();
}

// ── Firmy a kontakty ──

let _rfLeads = [];

async function loadFirmy() {
  const el = document.getElementById('firmy-table');
  if (!el) return;
  const data = await api('/api/prospects');
  if (!data) { el.innerHTML = offlineState(); return; }
  _rfLeads = data;
  navCount('nav-firmy', data.length);
  renderFirmy();
}

function renderFirmy() {
  const el = document.getElementById('firmy-table');
  if (!el) return;
  const q = (document.getElementById('firmy-search')?.value || '').trim().toLowerCase();
  const filter = document.getElementById('firmy-status')?.value || 'all';
  const known = ['new', 'queued', 'contacted', 'replied', 'interested', 'meeting'];
  const match = p => {
    if (q && ![p.company, p.first_name, p.last_name, p.email, p.title]
      .join(' ').toLowerCase().includes(q)) return false;
    if (filter === 'all') return true;
    if (filter === 'closed') return !known.includes(p.status);
    if (filter === 'new') return p.status === 'new' || p.status === 'queued';
    return p.status === filter;
  };
  const rows = _rfLeads.map((p, i) => [p, i]).filter(([p]) => match(p));
  if (!_rfLeads.length) {
    el.innerHTML = emptyState(icon('contacts'), 'Zatím žádné kontakty',
      'Jakmile rFlow najde první firmy a lidi, objeví se tady i s e-mailem a zdrojem.');
    return;
  }
  if (!rows.length) {
    el.innerHTML = emptyState(icon('discover'), 'Nic nenalezeno', 'Zkuste jiné hledání nebo jiný stav.');
    return;
  }
  let html = '<div class="table-card"><table><thead><tr><th>Firma</th><th>Kontaktní osoba</th>' +
    '<th>E-mail</th><th>Zdroj</th><th>Získáno</th><th>Stav</th></tr></thead><tbody>';
  for (const [p, i] of rows) {
    html += '<tr class="rf-row" onclick="rfOpenLead(' + i + ')" tabindex="0" onkeydown="if(event.key===\'Enter\')rfOpenLead(' + i + ')">' +
      '<td class="cell-main">' + escHtml(p.company || '—') + '</td>' +
      '<td>' + escHtml(rfPerson(p)) + '</td>' +
      '<td>' + (p.email ? escHtml(p.email) : '<span class="muted">—</span>') +
        '<div class="cell-sub">' + rfBadge(p.email_status || 'guess') + '</div></td>' +
      '<td class="muted">' + escHtml(sourceLabel(p.source) || '—') + '</td>' +
      '<td class="muted" style="white-space:nowrap">' + rfDate(p.created_at) + '</td>' +
      '<td>' + rfBadge(p.status) + '</td></tr>';
  }
  el.innerHTML = html + '</tbody></table></div>' +
    '<div class="table-foot">' + rows.length + ' z ' + _rfLeads.length + ' kontaktů</div>';
}

function rfOpenLead(index) {
  const p = _rfLeads[index];
  if (!p) return;
  const d = document.getElementById('rf-dialog');
  if (!d) return;
  d.innerHTML = '<div class="card" style="box-shadow:none;border:0;max-width:560px">' +
    '<div class="section-head"><div><h3 id="rf-dialog-title">' + escHtml(p.company || 'Kontakt') + '</h3>' +
    '<p class="muted">' + escHtml(rfPerson(p)) + ' · ' + rfBadge(p.status) + '</p></div>' +
    '<button class="btn btn-ghost btn-sm" onclick="rfCloseDialog()" aria-label="Zavřít">Zavřít</button></div>' +
    '<div class="form-row"><div class="form-group"><label class="form-label" for="rf-first">Jméno</label>' +
      '<input class="form-input" id="rf-first" value="' + escHtml(p.first_name || '') + '"></div>' +
    '<div class="form-group"><label class="form-label" for="rf-last">Příjmení</label>' +
      '<input class="form-input" id="rf-last" value="' + escHtml(p.last_name || '') + '"></div></div>' +
    '<div class="form-group"><label class="form-label" for="rf-email">E-mail</label>' +
      '<input class="form-input" id="rf-email" type="email" value="' + escHtml(p.email || '') + '">' +
      '<p class="desc">Změna adresy ji vrátí mezi neověřené, dokud ji rFlow znovu neověří.</p></div>' +
    '<div class="form-row"><div class="form-group"><label class="form-label" for="rf-title">Pozice</label>' +
      '<input class="form-input" id="rf-title" value="' + escHtml(p.title || '') + '"></div>' +
    '<div class="form-group"><label class="form-label" for="rf-phone">Telefon</label>' +
      '<input class="form-input" id="rf-phone" value="' + escHtml(p.phone || '') + '"></div></div>' +
    '<div class="form-group"><label class="form-label" for="rf-company">Firma</label>' +
      '<input class="form-input" id="rf-company" value="' + escHtml(p.company || '') + '"></div>' +
    '<p class="desc">Zdroj: ' + escHtml(sourceLabel(p.source) || '—') + ' · získáno ' + rfDate(p.created_at) + '</p>' +
    '<div class="page-actions"><button class="btn btn-primary" onclick="rfSaveLead(' + jsq(p.id) + ')">Uložit změny</button>' +
    '<button class="btn btn-secondary" onclick="rfCloseDialog()">Zrušit</button></div>' +
    '</div>';
  if (typeof d.showModal === 'function') d.showModal();
}

function rfCloseDialog() {
  const d = document.getElementById('rf-dialog');
  if (d && d.open) d.close();
}

async function rfSaveLead(id) {
  const value = name => (document.getElementById(name)?.value || '').trim();
  const payload = {
    first_name: value('rf-first'), last_name: value('rf-last'),
    email: value('rf-email'), title: value('rf-title'),
    phone: value('rf-phone'), company: value('rf-company'),
  };
  const data = await api('/api/prospects/' + encodeURIComponent(id) + '/profile', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(payload),
  });
  if (data && data.success) {
    showToast('Kontakt je uložený.', 'success');
    rfCloseDialog();
    loadFirmy();
  } else {
    showToast(failMsg(data, 'Změny se nepodařilo uložit.'), 'error');
  }
}

// ── E-mailové kampaně ──

let _rfCampaigns = [], _rfDrafts = [], _rfDraftEdit = null;

async function loadKampane() {
  const el = document.getElementById('kampane-list');
  const actions = document.getElementById('kampane-actions');
  if (!el) return;
  const [campaigns, outbox] = await Promise.all([api('/api/campaigns'), api('/api/outbox')]);
  if (!campaigns) { el.innerHTML = offlineState(); return; }
  _rfCampaigns = campaigns;
  _rfDrafts = (outbox && outbox.pending) || [];
  navCount('nav-kampane', _rfDrafts.filter(d => d.kind !== 'reply').length);

  const paused = !!(outbox && outbox.paused);
  actions.innerHTML =
    (paused
      ? '<button class="btn btn-primary btn-sm" onclick="rfSending(\'resume\')">Spustit odesílání</button>'
      : '<button class="btn btn-secondary btn-sm" onclick="rfSending(\'pause\')">Pozastavit odesílání</button>');

  if (!campaigns.length && !_rfDrafts.length) {
    el.innerHTML = emptyState(icon('campaigns'), 'Zatím žádné kampaně',
      'Kampaň vznikne, jakmile rFlow napíše první e-maily pro nalezené kontakty.');
    return;
  }

  const preview = rfDraftPreview(_rfDrafts.filter(d => d.kind !== 'reply').slice(0, 5));
  let html = '<div class="subhead">Náhled prvních pěti e-mailů</div>' +
    '<p class="desc" style="margin-bottom:12px">Než e-mail odejde, můžete upravit příjemce, předmět i obsah. Uložené změny se použijí při odesílání.</p>' +
    (preview || '<div class="card"><p class="muted">Momentálně není co kontrolovat. Nové e-maily se tu objeví, jak je rFlow napíše.</p></div>');

  html += '<div class="subhead">Kampaně</div>';
  if (!campaigns.length) {
    html += '<div class="card"><p class="muted">Zatím žádná kampaň.</p></div>';
  }
  campaigns.forEach(c => { html += rfCampaignCard(c); });
  html += '<p class="desc" style="margin-top:12px">Spuštění a pozastavení platí pro odesílání jako celek. ' +
    '„Ukončit“ zruší koncepty této kampaně čekající na schválení; naplánované e-maily zastavíte pozastavením odesílání.</p>';
  el.innerHTML = html;
}

function rfDraftPreview(drafts) {
  if (!drafts.length) return '';
  return drafts.map(d => {
    const ctx = d.context || {};
    const editing = _rfDraftEdit && _rfDraftEdit.id === d.id;
    const to = editing ? _rfDraftEdit.to_email : (d.to_email || '');
    const subject = editing ? _rfDraftEdit.subject : (d.subject || '');
    const body = editing ? _rfDraftEdit.body : (d.body || '');
    return '<div class="card rf-preview">' +
      '<div class="rf-preview-head"><div><b>' + escHtml(ctx.contact || rfPersonFromEmail(d.to_email)) + '</b>' +
        '<div class="cell-sub">' + escHtml(ctx.company || '') + ' · ' + escHtml(ctx.campaign || '') + '</div></div>' +
        rfBadge(d.status) + '</div>' +
      '<div class="form-group"><label class="form-label">Příjemce</label>' +
        '<input class="form-input" value="' + escHtml(to) + '" ' + (editing ? 'id="rf-draft-to"' : 'disabled') + '></div>' +
      '<div class="form-group"><label class="form-label">Předmět</label>' +
        '<input class="form-input" value="' + escHtml(subject) + '" ' + (editing ? 'id="rf-draft-subject"' : 'disabled') + '></div>' +
      '<div class="form-group"><label class="form-label">Obsah</label>' +
        '<textarea class="form-input" rows="7" ' + (editing ? 'id="rf-draft-body"' : 'disabled') + '>' + escHtml(body) + '</textarea></div>' +
      '<div class="page-actions">' +
        (editing
          ? '<button class="btn btn-primary btn-sm" onclick="rfSaveDraft(' + jsq(d.id) + ')">Uložit úpravy</button>' +
            '<button class="btn btn-secondary btn-sm" onclick="rfCancelDraftEdit()">Zrušit</button>'
          : '<button class="btn btn-secondary btn-sm" onclick="rfEditDraft(' + jsq(d.id) + ')">Upravit</button>' +
            '<button class="btn btn-primary btn-sm" onclick="rfApproveDraft(' + jsq(d.id) + ')">Schválit a zařadit k odeslání</button>') +
      '</div></div>';
  }).join('');
}

function rfPersonFromEmail(email) {
  return String(email || '').split('@')[0].replace(/[._-]+/g, ' ') || 'Příjemce';
}

function rfEditDraft(id) {
  const draft = _rfDrafts.find(d => d.id === id);
  if (!draft) return;
  _rfDraftEdit = {id: id, to_email: draft.to_email || '', subject: draft.subject || '', body: draft.body || ''};
  loadKampane();
}

function rfCancelDraftEdit() {
  _rfDraftEdit = null;
  rfReloadDrafts();
}

async function rfSaveDraft(id) {
  const payload = {
    to_email: (document.getElementById('rf-draft-to')?.value || '').trim(),
    subject: (document.getElementById('rf-draft-subject')?.value || '').trim(),
    body: (document.getElementById('rf-draft-body')?.value || '').trim(),
  };
  const data = await api('/api/outbox/' + encodeURIComponent(id) + '/edit', {
    method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload),
  });
  if (data && data.success) {
    showToast('Úpravy jsou uložené. E-mail odejde v této podobě.', 'success');
    _rfDraftEdit = null;
    rfReloadDrafts();
  } else {
    showToast(failMsg(data, 'Úpravy se nepodařilo uložit.'), 'error');
  }
}

async function rfApproveDraft(id) {
  const data = await api('/api/outbox/' + encodeURIComponent(id) + '/approve', {method: 'POST'});
  if (data && data.success) showToast('E-mail je schválený a zařazený k odeslání.', 'success');
  else showToast(failMsg(data, 'E-mail se nepodařilo schválit.'), 'error');
  _rfDraftEdit = null;
  rfReloadDrafts();
}

function rfReloadDrafts() {
  if (currentTab === 'konverzace') loadKonverzace();
  else loadKampane();
}

async function rfEndCampaign(campaignId) {
  const pending = _rfDrafts.filter(d => d.campaign_id === campaignId);
  if (!pending.length) {
    showToast('Tato kampaň nemá žádné e-maily čekající na odeslání.', 'success');
    return;
  }
  if (!window.confirm('Ukončit kampaň? Zruší se ' + pending.length + ' konceptů čekajících na schválení.')) return;
  let failed = 0;
  for (const draft of pending) {
    const data = await api('/api/outbox/' + encodeURIComponent(draft.id) + '/reject', {method: 'POST'});
    if (!data || !data.success) failed += 1;
  }
  showToast(failed ? 'Některé koncepty nešlo zrušit.' : 'Kampaň je ukončená, čekající koncepty jsou zrušené.',
    failed ? 'error' : 'success');
  loadKampane();
}

function rfCampaignCard(c) {
  const recipients = c.recipients || [];
  const total = recipients.length || (c.prospect_ids || []).length;
  const steps = (c.sequence || []).length;
  const pending = _rfDrafts.filter(d => d.campaign_id === c.id).length;
  const count = list => recipients.filter(r => list.includes(r.status)).length;
  const parts = [
    ['Kontaktováno', count(['contacted']), 'c-accent'],
    ['Odpověděli', count(['replied']), 'c-active'],
    ['Má zájem', count(['interested', 'meeting']), 'c-good'],
    ['Čeká', count(['new', 'queued']), 'c-accent-soft'],
  ].filter(p => p[1]);
  const bar = total && parts.length
    ? '<div class="campaign-progress"><div class="bar" role="img" aria-label="Rozložení kontaktů">' +
      parts.map(p => '<span class="' + p[2] + '" style="width:' + (100 * p[1] / total) + '%" title="' +
        p[0] + ': ' + p[1] + '"></span>').join('') + '</div>' +
      '<div class="campaign-legend">' + parts.map(p => '<span><i class="' + p[2] + '"></i>' + p[0] +
        ' <b>' + p[1] + '</b></span>').join('') + '</div></div>'
    : '';
  return '<div class="campaign-card"><div class="campaign-top">' +
    '<div class="campaign-title"><h3>' + escHtml(c.name || 'Kampaň bez názvu') + '</h3>' + rfBadge(c.status) + '</div>' +
    '<div class="meta"><span>' + total + ' ' + rfPlural(total, 'kontakt', 'kontakty', 'kontaktů') + '</span>' +
      '<span>' + steps + ' ' + rfPlural(steps, 'e-mail', 'e-maily', 'e-mailů') + ' v sekvenci</span>' +
      (pending ? '<span>' + pending + ' čeká na vás</span>' : '') +
      '<span>Vytvořeno ' + rfDate(c.created_at) + '</span></div>' + bar + '</div>' +
    '<div class="page-actions" style="margin-top:12px">' +
      '<button class="btn btn-secondary btn-sm" onclick="rfSending(\'resume\')">Spustit</button>' +
      '<button class="btn btn-secondary btn-sm" onclick="rfSending(\'pause\')">Pozastavit</button>' +
      '<button class="btn btn-ghost btn-sm" onclick="rfEndCampaign(' + jsq(c.id) + ')">Ukončit</button>' +
    '</div></div>';
}

// ── Konverzace ──

let _rfConvos = [], _rfConvoId = '', _rfConvoFilter = 'all';

async function loadKonverzace() {
  const list = document.getElementById('konv-list');
  if (!list) return;
  const [data, outbox] = await Promise.all([api('/api/conversations?awaiting=1'), api('/api/outbox')]);
  if (!data) { list.innerHTML = offlineState(); return; }
  _rfConvos = data;
  _rfRepliesOutbox = (outbox && outbox.pending) || [];
  const needs = data.filter(c => c.status === 'needs_human' || c.draft).length;
  navCount('nav-konverzace', needs);
  if (!data.length) {
    list.innerHTML = emptyState(icon('conversations'), 'Zatím žádná konverzace',
      'Jakmile někdo odpoví, celé vlákno se objeví tady.');
    document.getElementById('konv-thread').innerHTML = '<p class="muted">Vyberte konverzaci vlevo.</p>';
    return;
  }
  if (!_rfConvoId || !data.some(c => c.id === _rfConvoId)) {
    const first = data.find(c => c.status === 'needs_human' || c.draft) || data[0];
    _rfConvoId = first.id;
  }
  renderKonverzace();
}

function rfSetConvoFilter(f) { _rfConvoFilter = f; renderKonverzace(); }

function rfSelectConvo(id) { _rfConvoId = id; renderKonverzace(); }

function renderKonverzace() {
  const list = document.getElementById('konv-list');
  const thread = document.getElementById('konv-thread');
  if (!list || !thread) return;
  const filters = [
    ['all', 'Vše', () => true],
    ['needs', 'Čeká na vás', c => c.status === 'needs_human' || !!c.draft],
    ['open', 'Otevřené', c => c.status !== 'closed' && c.status !== 'awaiting_reply'],
    ['waiting', 'Bez odpovědi', c => c.status === 'awaiting_reply'],
  ];
  const bar = document.getElementById('konv-filters');
  if (bar) {
    bar.innerHTML = filters.map(f => '<button class="' + (f[0] === _rfConvoFilter ? 'on' : '') +
      '" aria-pressed="' + (f[0] === _rfConvoFilter) + '" onclick="rfSetConvoFilter(\'' + f[0] + '\')">' +
      f[1] + ' <span class="n">' + _rfConvos.filter(f[2]).length + '</span></button>').join('');
  }
  const filter = filters.find(f => f[0] === _rfConvoFilter) || filters[0];
  const shown = _rfConvos.filter(filter[2]);
  if (!shown.length) {
    list.innerHTML = '<div class="card"><p class="muted">Nic v tomto filtru.</p></div>';
  } else {
    list.innerHTML = shown.map(c => {
      const name = [c.first_name, c.last_name].filter(Boolean).join(' ') || c.company || c.prospect_email || 'Kontakt';
      const preview = rfLastLine(c);
      const needs = c.status === 'needs_human' || c.draft;
      return '<button class="inbox-row' + (c.id === _rfConvoId ? ' selected' : '') + (needs ? ' unread' : '') +
        '" onclick="rfSelectConvo(' + jsq(c.id) + ')">' +
        '<span class="inbox-row-head"><b>' + escHtml(name) + '</b><small>' + rfWhen(c.updated_at) + '</small></span>' +
        '<span class="muted">' + escHtml(c.company || c.prospect_email || '') + '</span>' +
        '<span class="inbox-row-preview">' + escHtml(preview) + '</span></button>';
    }).join('');
  }
  const convo = _rfConvos.find(c => c.id === _rfConvoId);
  thread.innerHTML = convo ? rfThread(convo) : '<p class="muted">Vyberte konverzaci vlevo.</p>';
}

function rfLastLine(c) {
  const items = (c.thread || []);
  const last = items[items.length - 1];
  if (last && last.content) return last.content.slice(0, 130);
  const email = (c.emails || [])[c.emails.length - 1];
  if (email && email.body) return email.body.slice(0, 130);
  return c.status === 'awaiting_reply' ? 'Čeká na odpověď' : 'Bez zpráv';
}

let _rfRepliesOutbox = [];

function rfThread(c) {
  const items = [];
  (c.emails || []).forEach(e => items.push({
    ts: e.sent_at, type: 'sent', subject: e.subject, body: e.body, step: e.step}));
  (c.thread || []).forEach(m => items.push({
    ts: m.timestamp, type: m.sender === 'prospect' ? 'in' : 'auto', body: m.content}));
  if (c.draft) items.push({ts: c.draft.send_at || c.updated_at, type: 'draft',
    subject: c.draft.subject, body: c.draft.body, id: c.draft.id});
  _rfRepliesOutbox
    .filter(d => d.kind === 'reply' && d.prospect_id === c.prospect_id && (!c.draft || d.id !== c.draft.id))
    .forEach(d => items.push({ts: d.send_at || d.created_at, type: 'draft',
      subject: d.subject, body: d.body, id: d.id}));
  items.sort((a, b) => {
    const x = parseTs(a.ts), y = parseTs(b.ts);
    return (isNaN(x) ? Infinity : x) - (isNaN(y) ? Infinity : y);
  });

  const name = [c.first_name, c.last_name].filter(Boolean).join(' ') || c.company || 'Kontakt';
  const head = '<div class="inbox-detail-head">' +
    '<div class="rf-thread-head"><div><h3>' + escHtml(name) + '</h3>' +
    '<div class="sub muted">' + escHtml([c.company, c.prospect_email].filter(Boolean).join(' · ')) + '</div></div>' +
    '<div>' + rfBadge(c.status) + '</div></div></div>';

  const messages = items.length
    ? '<div class="thread" style="padding:16px 0">' + items.map(it => {
        if (it.type === 'sent' || it.type === 'auto') {
          return '<div class="thread-msg sent"><div class="sender">' +
            (it.type === 'auto' ? 'rFlow · automaticky' : 'Odesláno') + ' · ' + rfWhen(it.ts) +
            (it.subject ? ' · ' + escHtml(it.subject) : '') + '</div>' + escHtml(it.body || '') + '</div>';
        }
        if (it.type === 'in') {
          return '<div class="thread-msg received"><div class="sender">' +
            escHtml(name) + ' · ' + rfWhen(it.ts) + '</div>' + escHtml(it.body || '') + '</div>';
        }
        const editing = _rfDraftEdit && _rfDraftEdit.id === it.id;
        return '<div class="thread-draft">' +
          '<div class="sender">' + icon('pen') + 'Koncept čeká na vaše schválení' +
            (it.ts ? ' · ' + rfWhen(it.ts) : '') + '</div>' +
          (editing
            ? '<div class="form-group"><label class="form-label">Předmět</label>' +
              '<input class="form-input" id="rf-draft-subject" value="' + escHtml(_rfDraftEdit.subject) + '"></div>' +
              '<div class="form-group"><label class="form-label">Obsah</label>' +
              '<textarea class="form-input" rows="6" id="rf-draft-body">' + escHtml(_rfDraftEdit.body) + '</textarea></div>' +
              '<div class="page-actions"><button class="btn btn-primary btn-sm" onclick="rfSaveDraft(' + jsq(it.id) + ')">Uložit</button>' +
              '<button class="btn btn-secondary btn-sm" onclick="rfCancelDraftEdit()">Zrušit</button></div>'
            : '<div class="td-body">' + escHtml(it.body || '') + '</div>' +
              '<div class="page-actions"><button class="btn btn-primary btn-sm" onclick="rfApproveDraft(' + jsq(it.id) + ')">Schválit a odeslat</button>' +
              '<button class="btn btn-secondary btn-sm" onclick="rfSetDraftEditForThread(' + jsq(it.id) + ')">Upravit</button></div>') +
          '</div>';
      }).join('') + '</div>'
    : '<p class="muted" style="padding:16px 0">Zatím žádné zprávy ve vlákně.</p>';

  const canReply = c.prospect_id && c.prospect_status !== 'opted_out' && c.prospect_email;
  const reply = canReply
    ? '<div class="card" style="margin-top:16px"><div class="form-group">' +
      '<label class="form-label" for="rf-reply">Ruční odpověď</label>' +
      '<textarea class="form-input" id="rf-reply" rows="4" placeholder="Napište, co chcete poslat…"></textarea></div>' +
      '<div class="page-actions"><button class="btn btn-primary btn-sm" onclick="rfSendReply()">Uložit ke schválení</button></div>' +
      '<p class="desc">Odpověď se uloží jako koncept. Odejde až po vašem schválení.</p></div>'
    : '<p class="desc" style="margin-top:16px">Tomuto kontaktu nelze odpovědět (odhlásil se nebo nemá adresu).</p>';

  return head + messages + reply;
}

function rfSetDraftEditForThread(id) {
  const convo = _rfConvos.find(c => c.id === _rfConvoId) || {};
  const draft = _rfRepliesOutbox.find(d => d.id === id) ||
    (convo.draft && convo.draft.id === id ? convo.draft : null);
  if (!draft) return;
  _rfDraftEdit = {id: id, subject: draft.subject || '', body: draft.body || ''};
  renderKonverzace();
}

async function rfSendReply() {
  const box = document.getElementById('rf-reply');
  const body = (box && box.value || '').trim();
  if (!body) { showToast('Napište text odpovědi.', 'error'); return; }
  if (!_rfConvoId) return;
  const data = await api('/api/conversations/' + encodeURIComponent(_rfConvoId) + '/reply', {
    method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({body}),
  });
  if (data && data.success) {
    showToast('Odpověď je uložená a čeká na schválení.', 'success');
    loadKonverzace();
  } else {
    showToast(failMsg(data, 'Odpověď se nepodařilo uložit.'), 'error');
  }
}

// Boot on the overview screen instead of the old Today tab.
currentTab = 'prehled';
loadPrehled();
