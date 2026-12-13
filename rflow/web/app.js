let currentTab = 'today';
let companyDrill = false;      // true while viewing a single company's contacts
let _companies = [], _prospects = [], _campaigns = [];
let _signals = null;           // last /api/signals payload, for the cohort builder
let _desk = { items: [], i: 0 };
let _inboxFolder = 'inbox', _inboxSelected = '', _inboxSearchTimer = null;
let _operatorControls = null, _knowledgeEntries = [], _knowledgePreview = null;
let _acqPoll = null;
let _acqPlan = null;   // last acquisition plan displayed to the operator

// ── Appearance ──
//
// Three states, not two: "auto" follows the OS and is the default, so the
// dashboard matches the rest of your machine until you deliberately override
// it. Stored per-browser; nothing is sent anywhere.

const THEMES = ['auto', 'light', 'dark'];

function applyTheme(mode) {
  const root = document.documentElement;
  if (mode === 'auto') root.removeAttribute('data-theme');
  else root.setAttribute('data-theme', mode);
  document.querySelectorAll('[data-theme-opt]').forEach((b) =>
    b.setAttribute('aria-pressed', String(b.dataset.themeOpt === mode)));
}

function setTheme(mode) {
  try { localStorage.setItem('rflow-theme', mode); } catch { /* private mode */ }
  applyTheme(mode);
}

(function initTheme() {
  let saved = 'auto';
  try {
    // Carry the choice over from Harvey, rFlow's old name.
    const legacy = localStorage.getItem('harvey-theme');
    if (legacy && !localStorage.getItem('rflow-theme')) localStorage.setItem('rflow-theme', legacy);
    if (legacy) localStorage.removeItem('harvey-theme');
    saved = localStorage.getItem('rflow-theme') || 'auto';
  } catch { /* ignore */ }
  applyTheme(THEMES.includes(saved) ? saved : 'auto');
})();

// ── Utilities ──

function escHtml(s) {
  if (s === null || s === undefined || s === '') return '';
  return String(s).replace(/[&<>"']/g, ch => (
    {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch]
  ));
}

// A value placed inside an onclick handler as a JS string: JSON-quote it,
// then escape for the attribute (escHtml alone is undone before the JS runs).
function jsq(v) {
  return escHtml(JSON.stringify(String(v ?? '')));
}

// The reason a failed action gave, or a fallback when it gave none.
function failMsg(data, fallback) {
  return (data && (data.message || data.error || data.detail)) || fallback;
}

// Lookup tables keyed by stored strings: "constructor" must not hit Object's.
function own(table, key) {
  return Object.prototype.hasOwnProperty.call(table, key) ? table[key] : undefined;
}

// Links built from collected data (websites, profiles) open only as http(s):
// a javascript: URL from a scraped page must never run in the dashboard.
function safeHref(u) {
  const s = String(u || '').trim();
  return /^https?:\/\//i.test(s) ? escHtml(s) : '';
}

// ── One status vocabulary ──
//
// rFlow's tables each carry their own words for state: a prospect is `new`,
// a campaign is `draft`, an email is `pending_review`, a signal is `proposed`.
// Five of those mean "waiting on you" and the old dashboard styled every one
// differently. Everything now resolves through this map, so a status reads the
// same way no matter which table it came out of.
//
// tone: waiting (needs a human) | active (in flight) | good | bad | idle
const STATUS = {
  // prospects
  new:            ['New', 'active'],
  contacted:      ['Contacted', 'active'],
  replied:        ['Replied', 'good'],
  accepted_offer: ['Said yes to your offer', 'good'],
  interested:     ['Interested', 'good'],
  meeting:        ['Meeting booked', 'note'],
  not_interested: ['Not interested', 'bad'],
  bounced:        ['Bounced', 'bad'],
  write_failed:   ["Couldn't write", 'bad'],
  no_tip:         ['Nothing to write about yet', 'idle'],
  queued:         ['Queued', 'active'],
  opted_out:      ['Opted out', 'bad'],
  // campaigns
  draft:          ['Draft', 'waiting'],
  active:         ['Active', 'good'],
  completed:      ['Completed', 'idle'],
  paused:         ['Paused', 'bad'],
  // conversations
  open:           ['Open', 'active'],
  closed:         ['Closed', 'idle'],
  closed_won:     ['Won', 'good'],
  closed_lost:    ['Lost', 'bad'],
  objection:      ['Objection', 'waiting'],
  question:       ['Question', 'active'],
  ooo:            ['Out of office', 'idle'],
  wrong_person:   ['Wrong person', 'waiting'],
  unsubscribe:    ['Unsubscribed', 'bad'],
  escalate:       ['Needs a human', 'bad'],
  needs_human:    ['Needs you', 'waiting'],
  // outbox
  pending_review: ['Waiting on you', 'waiting'],
  approved:       ['Approved', 'good'],
  sending:        ['Sending now', 'active'],
  scheduled:      ['Scheduled', 'active'],
  sent:           ['Sent', 'good'],
  awaiting_reply: ['Awaiting reply', 'active'],
  failed:         ['Failed', 'bad'],
  rejected:       ['Rejected', 'idle'],
  cancelled:      ['Cancelled', 'idle'],
  // signals
  proposed:       ['Waiting on you', 'waiting'],
  confirmed:      ['Confirmed', 'good'],
  // email deliverability
  verified:       ['Verified', 'good'],
  risky:          ['Catch-all', 'waiting'],
  guess:          ['Unverified', 'idle'],
  invalid:        ['Invalid', 'bad'],
  // runs
  running:        ['Running', 'active'],
  stale:          ['Stale', 'bad'],
  stalled:        ['Stopped', 'bad'],
};

function statusMeta(status) {
  const key = String(status || '').toLowerCase().replace(/[^a-z0-9]+/g, '_');
  const hit = own(STATUS, key);
  if (hit) return { label: hit[0], tone: hit[1] };
  const label = String(status || 'unknown').replace(/_/g, ' ');
  return { label: label.charAt(0).toUpperCase() + label.slice(1), tone: 'idle' };
}

function badge(status) {
  const m = statusMeta(status);
  return '<span class="badge t-' + m.tone + '">' + escHtml(m.label) + '</span>';
}

function formatDate(d) {
  if (!d) return '';
  try {
    let t = String(d).trim().replace(' ', 'T');
    if (/^\d{4}-\d\d-\d\dT/.test(t) && !/[zZ]$|[+-]\d\d:?\d\d$/.test(t)) t += 'Z';  // stored UTC
    const dt = new Date(t);
    if (isNaN(dt)) return escHtml(d);
    return dt.toLocaleString('en-US', {month:'short',day:'numeric',hour:'numeric',minute:'2-digit'});
  } catch { return escHtml(d); }
}

// ── Small render helpers ──

// The sprite in index.html holds every icon; this just references one.
function icon(name, cls) {
  return '<svg class="icon' + (cls ? ' ' + cls : '') + '" aria-hidden="true"><use href="#i-' + name + '"/></svg>';
}

function initials(first, last) {
  const a = String(first || '').trim(), b = String(last || '').trim();
  const ch = x => Array.from(x)[0] || '';  // whole characters, not UTF-16 halves
  const s = (ch(a) + ch(b)) || '?';
  return escHtml(s.toUpperCase());
}

// Stored times are UTC, often without a zone ("2026-10-21 03:07:57").
function parseTs(d) {
  let t = String(d || '').trim().replace(' ', 'T');
  if (t && !/[zZ]$|[+-]\d\d:?\d\d$/.test(t)) t += 'Z';
  return new Date(t);
}

// "3m ago", "5h ago", "Yesterday", then a date: recent things read faster.
function relTime(d) {
  if (!d) return '';
  const dt = parseTs(d);
  if (isNaN(dt)) return escHtml(d);
  const mins = Math.round((Date.now() - dt) / 60000);
  if (mins < -1 && mins > -60) return 'in ' + -mins + 'm';
  if (mins < -1 && mins > -60 * 24) return 'in ' + Math.round(-mins / 60) + 'h';
  if (mins >= -1 && mins < 1) return 'just now';
  if (mins >= 1 && mins < 60) return mins + 'm ago';
  if (mins >= 60 && mins < 60 * 24) return Math.round(mins / 60) + 'h ago';
  if (mins >= 60 * 24 && mins < 60 * 48) return 'Yesterday';
  const opts = {month: 'short', day: 'numeric'};
  if (dt.getFullYear() !== new Date().getFullYear()) opts.year = 'numeric';
  return dt.toLocaleDateString('en-US', opts);
}

function dayLabel(d) {
  const dt = parseTs(d);
  if (isNaN(dt)) return '';
  const today = new Date(); today.setHours(0, 0, 0, 0);
  const that = new Date(dt); that.setHours(0, 0, 0, 0);
  const diff = Math.round((today - that) / 86400000);
  if (diff === 0) return 'Today';
  if (diff === 1) return 'Yesterday';
  return dt.toLocaleDateString('en-US', {weekday: 'long', month: 'short', day: 'numeric'});
}

function timeOfDay(d) {
  const dt = parseTs(d);
  return isNaN(dt) ? '' : dt.toLocaleTimeString('en-US', {hour: 'numeric', minute: '2-digit'});
}

// Columns of a tiny bar chart; the last day is "today".
function sparkBars(values, title) {
  const vals = (values || []).map(v => Number(v) || 0);
  if (!vals.length) return '';
  const max = Math.max(...vals, 1);
  return '<span class="spark" role="img" aria-label="' + escHtml(title || 'trend') + '">' +
    vals.map((v, i) => '<i class="' + (v ? 'on' : '') + '" style="height:' +
      Math.max(2, Math.round(v / max * 28)) + 'px" title="' + v + '"></i>').join('') + '</span>';
}

// A segmented meter, 0-100.
function meterHtml(pct, segments) {
  const n = segments || 10;
  const v = Math.max(0, Math.min(100, Number(pct) || 0));
  const on = Math.round(v / 100 * n);
  return '<span class="meter-row"><span class="meter" role="meter" aria-valuemin="0" ' +
    'aria-valuemax="100" aria-valuenow="' + v + '">' +
    Array.from({length: n}, (_, i) => '<i class="' + (i < on ? 'on' : '') + '"></i>').join('') +
    '</span><span class="v">' + v + '</span></span>';
}

const SOURCE_LABELS = {
  company_website: 'Team page', known_company_backfill: 'Team page',
  scraped_mailto: 'Published address', hunter_domain_search: 'Hunter', linkedin_search: 'LinkedIn',
  job_board: 'Job board', web_search: 'Web search', company_inbox: 'Company inbox',
  osm: 'OpenStreetMap', dataforseo_listings: 'DataForSEO', dataforseo_serp: 'DataForSEO SERP', dataforseo_maps: 'DataForSEO Maps',
  serper: 'Serper', tinyfish: 'TinyFish', scavio_maps: 'Scavio Maps', scavio_search: 'Scavio Search',
};
function sourceLabel(s) {
  if (!s) return '';
  return escHtml(Object.prototype.hasOwnProperty.call(SOURCE_LABELS, s) ? SOURCE_LABELS[s]
    : String(s).replace(/_/g, ' ').replace(/^./, c => c.toUpperCase()));
}

const AGENT_ICONS = {scout: 'discover', writer: 'pen', sender: 'campaigns', handler: 'message',
                     analyst: 'usage', user: 'contacts', main: 'refresh'};
// One plain sentence per logged action, from the details each agent records.
function actionText(a) {
  const d = a.details || {};
  const who = escHtml(d.prospect_email || d.prospect || d.to || '');
  const camp = escHtml(d.campaign_name || d.campaign || '');
  const intent = d.intent ? ' · ' + escHtml(String(d.intent).replace(/_/g, ' ')) : '';
  const n = (v, one, many) => (Number(v) || 0) + ' ' + ((Number(v) || 0) === 1 ? one : many);
  switch (a.action_type) {
    case 'prospect': return 'Found ' + n(d.prospects_found, 'new contact', 'new contacts');
    case 'write_campaign': return 'Wrote “' + camp + '” for ' + n(d.prospect_count, 'contact', 'contacts');
    case 'write_failed': return 'Couldn’t write for some contacts' + (camp ? ' in “' + camp + '”' : '');
    case 'stage_campaign': return 'Queued ' + n(d.staged, 'email', 'emails') + ' from “' + camp + '”' +
      (d.mode ? ' · ' + escHtml(d.mode) : '');
    case 'send_campaign': return 'Sent “' + camp + '” to Instantly · ' + n(d.leads_added, 'lead', 'leads');
    case 'email_sent': return d.kind === 'reply' ? 'Sent a reply to ' + who
      : 'Sent email ' + escHtml(String(d.step || 1)) + ' to ' + who;
    case 'reply': return 'Answered ' + who + intent;
    case 'reply_queued': return 'Drafted a reply to ' + who + intent;
    case 'opt_out': return who + ' opted out' + (d.why ? ' · ' + escHtml(d.why) : '');
    case 'opt_out_undone': return 'You undid ' + (who || 'a contact') + '’s opt-out';
    case 'reply_after_opt_out': return who + ' wrote again after opting out · no reply sent';
    case 'escalation': return 'Flagged ' + who + ' for you' + (d.reason ? ' · ' + escHtml(d.reason) : '');
    case 'bounce': return 'Email to ' + who + ' bounced';
    case 'manual_send': return 'You marked a contact as emailed by hand';
    case 'manual_send_undone': return 'You undid a hand-sent mark';
    case 'outbox_edited': return 'You edited a draft';
    case 'conversation_status':
      return d.to === 'closed' ? 'You closed a conversation'
        : d.from === 'needs_human' ? 'You handed a conversation back to rFlow' : 'You reopened a conversation';
  }
  const text = escHtml(String(a.action_type || '').replace(/_/g, ' '));
  return a.agent === 'main' ? 'Heartbeat: ' + text : text;
}

function emptyState(glyph, title, copy) {
  return '<div class="empty"><div class="glyph">' + glyph + '</div>' +
    '<div class="title">' + title + '</div>' +
    '<div class="copy">' + copy + '</div></div>';
}

function offlineState() {
  return emptyState('&#9888;', 'Dashboard can\'t reach the server',
    'The dashboard process may have stopped. Restart it with <b>rflow dashboard</b> and refresh this page.');
}

async function api(path, opts) {
  try {
    const r = await authFetch(path, opts);
    if (await lockIfRefused(r)) return null;
    if (!r.ok) {
      // An action the server refused says why ("a run is already going");
      // pass that body on so the toast can show it. Reads stay null.
      if (!opts || !opts.method || opts.method === 'GET') return null;
      const body = await r.json().catch(() => null);
      const result = {success: false, http_status: r.status,
                      ...(body && typeof body === 'object' ? body : {})};
      if (!result.message) result.message = refusedMessage(path, r.status, result.detail);
      return result;
    }
    return await r.json();
  } catch {
    return null;
  }
}

// A refusal with no message of its own: FastAPI's {"detail": ...} for a
// route the running backend doesn't have, or a body that isn't JSON at all.
function refusedMessage(path, status, detail) {
  if (status === 404 || status === 405) {
    return 'The running R Flow backend has no handler for ' + path + ' (HTTP ' + status +
      '). It was started before the current update. Quit R Flow and open it again.';
  }
  const why = typeof detail === 'string' ? detail
    : detail ? JSON.stringify(detail).slice(0, 200) : 'no details returned';
  return 'Request to ' + path + ' failed (HTTP ' + status + '): ' + why + '.';
}

// The backend keeps the Python it started with. When the files on disk are
// newer, actions added since then return 404, so say so instead of failing.
async function checkBackendVersion() {
  const info = await api('/api/instance');
  const stale = Boolean(info) && (info.stale === true || !info.code_version);
  let el = document.getElementById('backend-stale');
  if (!stale) { if (el) el.remove(); return; }
  if (el) return;
  const host = document.querySelector('.content-inner');
  if (!host) return;
  el = document.createElement('div');
  el.id = 'backend-stale';
  el.className = 'banner bad';
  el.innerHTML = icon('alert') + '<div><b>The R Flow backend is out of date</b>' +
    '<p style="color:inherit">It was started' + (info.pid ? ' (process ' + escHtml(String(info.pid)) + ')' : '') +
    ' before the current code was installed, so newer actions such as acquisition ' +
    'controls are unavailable. Quit R Flow and open it again.</p></div>';
  host.prepend(el);
}

// ── Locked: no token, a wrong one, or the server can't load its own ──

let _locked = false;

async function lockIfRefused(r) {
  if (r.status !== 401 && r.status !== 503) {
    if (r.ok && _locked) hideLock();
    return false;
  }
  let why = '';
  if (r.status === 503) {
    try { why = ((await r.json()) || {}).message || ''; } catch { /* ignore */ }
  }
  showLock(r.status === 503
    ? 'The dashboard server can\'t use its token file, so it is refusing every request. ' + why
    : authToken()
      ? 'The saved token was not accepted (the dashboard may have a new one).'
      : 'This tab doesn\'t have the dashboard token yet.');
  return true;
}

function showLock(reason) {
  _locked = true;
  const el = document.getElementById('lock-screen');
  if (!el) return;
  document.getElementById('lock-reason').textContent = reason;
  el.style.display = 'flex';
  const dot = document.getElementById('header-dot');
  const text = document.getElementById('header-status-text');
  if (dot) dot.className = 'status-dot offline';
  if (text) text.textContent = 'Locked';
}

function hideLock() {
  _locked = false;
  const el = document.getElementById('lock-screen');
  if (el) el.style.display = 'none';
}

function unlockWithToken(event) {
  event.preventDefault();
  const input = document.getElementById('lock-token');
  const value = (input.value || '').trim();
  input.value = '';
  if (!setAuthToken(value)) {
    document.getElementById('lock-reason').textContent =
      'That doesn\'t look like a dashboard token. Copy it again from the link or data/dashboard-token.';
    return;
  }
  hideLock();
  loadCurrentTab();
  loadSystemStatus();
}

// Downloads go through the same authorised fetch and are handed to the
// browser as a local blob, so no download URL ever carries the token.
async function downloadCsv(path, filename, btn) {
  if (btn) btn.disabled = true;
  try {
    const r = await authFetch(path);
    if (await lockIfRefused(r)) return;
    if (!r.ok) { showToast('Export failed.', 'error'); return; }
    const href = URL.createObjectURL(await r.blob());
    const a = document.createElement('a');
    a.href = href;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(href), 10000);
  } catch {
    showToast('Export failed — is the dashboard still running?', 'error');
  } finally {
    if (btn) btn.disabled = false;
  }
}

function showToast(msg, type) {
  const t = document.createElement('div');
  t.className = 'toast ' + type;
  t.textContent = msg;
  document.body.appendChild(t);
  setTimeout(() => t.remove(), 2600);
}

function toggleVisibility(inputId) {
  const el = document.getElementById(inputId);
  el.type = el.type === 'password' ? 'text' : 'password';
}

// ── Tabs ──

function showTab(id, btn) {
  currentTab = id;
  if (id === 'companies') companyDrill = false;
  document.querySelectorAll('.section').forEach(s => s.classList.remove('active'));
  document.querySelectorAll('nav button').forEach(b => b.classList.remove('active'));
  document.getElementById(id).classList.add('active');
  if (btn) btn.classList.add('active');
  loadCurrentTab();
}

function loadCurrentTab() {
  switch (currentTab) {
    case 'today': loadLiveStatus(); loadRenameNotice(); loadToday(); loadTrend(); loadFunnel(); loadSetupStatus(); loadRuns(); loadTodayActivity(); break;
    case 'signals': loadSignals(); break;
    case 'discover': loadDiscoverProviders(); break;
    case 'companies': if (!companyDrill) loadCompanies(); break;
    case 'prospects': loadProspects(); break;
    case 'campaigns': loadCampaigns(); break;
    case 'outbox': loadOutbox(); break;
    case 'inbox': loadInbox(); break;
    case 'operator': loadOperatorCenter(); break;
    case 'conversations': loadConversations(); break;
    case 'activity': loadActivity(); break;
    case 'inboxes': loadInboxes(); break;
    case 'usage': loadUsage(); break;
    case 'settings': loadSettings(); loadSendingModeCard(); break;
    case 'company': loadCompany(); break;
    case 'acquisition': loadAcquisition(); break;
    case 'controls': loadSystemStatus(); break;
    case 'sales-dashboard': loadSalesDashboard(); break;
  }
}

// ── Acquisition control ──

async function loadAcquisition() {
  const data = await api('/api/acquisition/status');
  const status = document.getElementById('acquisition-status');
  if (!data || data.error) {
    status.innerHTML = emptyState(icon('alert'), 'Acquisition status unavailable',
      escHtml((data && data.error) || 'The dashboard server could not be reached.'));
    return;
  }
  const settings = data.settings || {};
  const job = data.job || {};
  const progress = job.progress || {};
  const metrics = job.metrics || {};
  const labels = {
    idle: 'Idle', running: 'Running', paused: 'Paused', completed: 'Completed',
    failed: 'Failed', cancelled: 'Cancelled'
  };
  const stateLabel = labels[job.status] || 'Error';
  status.innerHTML =
    '<div class="acq-status-card"><span class="muted">Job status</span><strong>' +
    escHtml(stateLabel) + '</strong></div>' +
    '<div class="acq-status-card"><span class="muted">Current stage</span><strong>' +
    escHtml(job.stage_label || 'None') + '</strong></div>' +
    '<div class="acq-status-card"><span class="muted">Background scheduler</span><strong>Inactive</strong></div>' +
    '<div class="acq-status-card"><span class="muted">Database</span><strong>' +
    (data.database && data.database.available ? 'Active' : 'Not configured') + '</strong></div>';
  const total = Number(progress.total || 0);
  const processed = Number(progress.processed || 0);
  const percent = total > 0 ? Math.max(0, Math.min(100, Math.round(processed * 100 / total))) : 0;
  document.getElementById('acq-progress').innerHTML =
    '<div class="acq-progress">' +
    '<div class="acq-progress-line"><strong>' + escHtml(job.stage_label || 'Waiting for an operator') +
    '</strong><span class="muted">' + (total > 0
      ? escHtml(processed + ' / ' + total + ' · ' + percent + '%')
      : 'No stage progress reported yet') + '</span></div>' +
    (total > 0 ? '<div class="acq-progress-track" role="progressbar" aria-valuenow="' +
      percent + '" aria-valuemin="0" aria-valuemax="100"><div class="acq-progress-fill" style="width:' +
      percent + '%"></div></div>' : '') + '</div>';
  document.getElementById('acq-metrics').innerHTML = [
    ['Businesses', metrics.businesses_profiled, 'profiled / ' + (metrics.businesses_total ?? 0)],
    ['Remaining to profile', metrics.businesses_remaining ?? 0, 'businesses'],
    ['Emails found', metrics.emails_found ?? 0, 'saved contacts'],
    ['Emails verified', metrics.emails_verified ?? 0, 'verified addresses'],
    ['Drafts', metrics.drafts_generated ?? 0, 'first-touch drafts'],
    ['Stage errors', progress.errors ?? 0, 'current job'],
    ['Skipped', progress.skipped ?? 0, 'current job'],
    ['Provider cost today', '$' + Number(metrics.provider_cost_today_usd || 0).toFixed(4), 'discovery only']
  ].map(item => '<div class="acq-metric"><span>' + escHtml(String(item[0])) +
    '</span><strong>' + escHtml(String(item[1])) + '</strong><span>' +
    escHtml(String(item[2])) + '</span></div>').join('');
  const last = document.getElementById('acq-last-run');
  const result = job.result && Object.keys(job.result).length
    ? ' · Result: ' + escHtml(JSON.stringify(job.result)) : '';
  const error = job.error ? '<p class="text-bad">' + escHtml(job.error) + '</p>' : '';
  const blockers = (job.blockers || []).map(item =>
    '<p class="text-bad">Waiting: ' + escHtml(item) + '</p>').join('');
  last.innerHTML = '<strong>' + escHtml(stateLabel) + '</strong>' +
    (job.stage_label ? '<p>Stage: ' + escHtml(job.stage_label) + result + '</p>' : '') +
    (job.updated_at ? '<p>Last activity: ' + escHtml(job.updated_at) + '</p>' : '') +
    '<p>Discovery cap: $' + escHtml(String(settings.max_spend ?? 'not configured')) +
    ' · Profile batch: ' + escHtml(String(settings.profile_limit ?? 'not configured')) +
    ' · Draft target/day: ' + escHtml(String(settings.draft_target ?? 'not configured')) + '</p>' +
    error + blockers;
  const legacy = document.getElementById('acq-legacy-schedule');
  legacy.textContent = settings.legacy_schedule_configured
    ? 'A daily schedule remains saved in the existing configuration. It is not started or executed.'
    : 'No legacy daily schedule is enabled. R Flow does not schedule recurring acquisition.';
  const workerActive = Boolean(job.worker_active);
  const running = job.status === 'running';
  const paused = job.status === 'paused';
  document.getElementById('acq-go').disabled = workerActive || running || paused;
  document.getElementById('acq-pause').disabled = !running;
  document.getElementById('acq-resume').disabled = !paused || workerActive;
  document.getElementById('acq-stop').disabled = !(running || paused);
  if (workerActive || running) {
    if (!_acqPoll) _acqPoll = setInterval(loadAcquisition, 2500);
  } else if (_acqPoll) {
    clearInterval(_acqPoll);
    _acqPoll = null;
  }
}

async function runAcquisition(action) {
  const url = action === 'next'
    ? '/api/acquisition/start/next'
    : '/api/acquisition/' + action;
  const opts = {method: 'POST'};
  // Go starts exactly the stage and record set that were displayed: echo the
  // plan back so the backend can refuse a silent stage switch.
  if (action === 'next' && _acqPlan) {
    opts.headers = {'Content-Type': 'application/json'};
    opts.body = JSON.stringify({planned: _acqPlan});
  }
  const data = await api(url, opts);
  showToast(data && data.success
    ? (data.stage ? data.message + ': ' + data.stage : data.message)
    : (data && data.message) ||
      'Could not reach the R Flow backend for ' + url + '. Check that R Flow is still running.',
    data && data.success ? 'success' : 'error');
  if (!(data && data.success)) {
    checkBackendVersion();
    // The backend refused because the displayed plan is stale (a different
    // stage or record set is now eligible). Show the updated plan and require
    // a fresh operator action instead of executing anything.
    if (data && data.http_status === 409 && data.plan) {
      _acqPlan = data.plan;
      await loadLiveStatus();
    }
    return;
  }
  await loadAcquisition();
}

// ── Today: what needs a human ──

async function loadToday() {
  const data = await api('/api/today');
  const el = document.getElementById('today-queue');
  if (!data) { el.innerHTML = offlineState(); return; }
  if (data.error) {
    // A failed check must never read as "Nothing needs you".
    el.innerHTML = emptyState(icon('alert'), 'Couldn\'t check what needs you',
      'The dashboard hit an error reading rFlow\'s data: ' + escHtml(data.error));
    return;
  }

  navCount('nav-today', (data.items || []).filter(i => i.tone !== 'good').length);
  navCount('nav-outbox', (data.stats || {}).outbox_pending || 0);
  navCount('nav-signals', (data.stats || {}).signals_proposed || 0);
  navCount('nav-conversations', (data.stats || {}).needs_human || 0);
  _todayStats = data.stats || {};
  renderFigures(_todayStats);

  const items = data.items || [];
  if (!items.length) {
    el.innerHTML = '<div class="queue-clear">' +
      '<div class="queue-icon">' + icon('check') + '</div><div>' +
      '<div class="qtitle">Nothing needs you</div>' +
      '<div class="qdetail">rFlow has everything it needs. Anything that requires a ' +
      'decision — an email to approve, a signal to confirm — shows up here.</div>' +
      '</div></div>';
    return;
  }

  const glyph = {bad: 'alert', warn: 'flag', good: 'check'};
  el.innerHTML = '<div class="queue">' + items.map(it => {
    const tone = escHtml(it.tone || 'warn');
    return '<div class="queue-item ' + tone + '">' +
      '<div class="queue-icon">' + icon(glyph[it.tone] || 'flag') + '</div>' +
      '<div class="qtext">' +
        '<div class="qtitle">' + escHtml(it.title) + '</div>' +
        '<div class="qdetail">' + escHtml(it.detail) + '</div>' +
      '</div>' +
      '<button class="btn btn-secondary btn-sm" onclick="goTab(' + jsq(it.tab) + ')">' +
        escHtml(it.action) + icon('arrow') + '</button>' +
    '</div>';
  }).join('') + '</div>';
}

// ── Live status: the "what's happening?" answer, kept on screen ──

async function loadLiveStatus() {
  const el = document.getElementById('live-status');
  if (!el) return;
  const d = await api('/api/live-status');
  if (!d || !Array.isArray(d.steps)) {
    // Keep the last good numbers on screen, but never let them pass for live.
    const flag = el.querySelector('.live-flag');
    if (flag) flag.textContent = "Can't reach rFlow right now — numbers below may be old.";
    else el.innerHTML = '<p class="muted live-flag">Can\'t reach rFlow right now. ' +
      'Is the dashboard window still open?</p>';
    return;
  }
  _acqPlan = d.plan || null;
  const glyph = {done: icon('check'), running: '<span class="pulse"></span>', partial: '', waiting: ''};
  const fill = {done: 'var(--good)', running: 'var(--accent)', partial: 'var(--accent)', waiting: 'var(--line-strong)'};
  const rows = d.steps.map(s => {
    const st = Object.prototype.hasOwnProperty.call(glyph, s.state) ? s.state : 'waiting';
    const pct = s.total ? Math.min(100, Math.round(100 * s.done / s.total)) : 0;
    const bar = s.total
      ? '<div class="bar"><span style="width:' + pct + '%;background:' + fill[st] + '"></span></div>'
      : '';
    return '<div class="step">' +
      '<span class="step-icon ' + st + '">' + glyph[st] + '</span>' +
      '<span class="step-label">' + escHtml(s.label) + '</span>' +
      '<span class="step-detail">' + escHtml(s.detail) + '</span>' + bar +
    '</div>';
  }).join('');
  const jobName = r => r.stage === 'profile' ? 'Reading websites'
    : r.stage === 'discover' ? 'Searching for businesses (' + (r.provider || '') + ')'
    : String(r.stage || 'Job');
  const running = d.running || [];
  const runningHtml = running.length
    ? running.map(r => '<span class="live-now"><span class="pulse"></span>' + escHtml(jobName(r)) +
        ' · ' + r.elapsed_min + ' min' + (r.eta_text ? ' · ' + escHtml(r.eta_text) : '') + '</span>').join('')
    : '<span class="live-now">Nothing running right now</span>';
  const stoppedHtml = (d.stopped || []).length
    ? '<div class="banner bad" style="margin:8px 0 0">' + icon('alert') + '<p style="color:inherit">' +
      (d.stopped || []).map(r => escHtml(jobName(r))).join(', ') + ' stopped before finishing.</p></div>'
    : '';
  const nextRunsAcquisition = ['controls', 'discover'].includes(d.next_tab);
  const nextAction = nextRunsAcquisition
    ? 'runAcquisition(\'next\')'
    : 'goTab(' + jsq(d.next_tab) + ')';
  el.innerHTML =
    '<div class="live-head">' + runningHtml +
      '<span class="setup-pct">Cost so far $' + Number(d.cost_usd || 0).toFixed(2) + '</span></div>' +
    stoppedHtml +
    '<div class="steps">' + rows + '</div>' +
    (d.next ? '<div class="live-next">' + icon('arrow') + '<span><b>Next</b> · ' + escHtml(d.next) + '</span>' +
      (d.next_tab ? '<button class="btn btn-secondary btn-sm" onclick="' + nextAction + '">' +
        (nextRunsAcquisition ? 'Go · Run stage' : 'Go') + '</button>' : '') +
      '</div>' : '') +
    '<div class="live-flag">Updated ' + new Date().toLocaleTimeString() + ' · refreshes every 10 seconds</div>';
}

// KPI cards. Totals come from /api/today; the 14-day bars from /api/trend.
function renderFigures(stats) {
  const el = document.getElementById('today-kpis');
  if (!el) return;
  const t = _trend || {};
  const sum = a => (a || []).reduce((x, y) => x + (Number(y) || 0), 0);
  const last7 = a => sum((a || []).slice(-7));
  const card = (label, value, spark, note) =>
    '<div class="kpi"><div class="kpi-label">' + label + '</div>' +
    '<div class="kpi-main"><span class="kpi-value' + (value ? '' : ' zero') + '">' + value + '</span>' + spark + '</div>' +
    '<span class="kpi-note">' + note + '</span></div>';

  // Instantly sends from its own servers, so the Outbox never sees them.
  const sent = stats.email_provider === 'instantly'
    ? card('Emails sent', '&mdash;', '', 'Instantly tracks sends')
    : card('Emails sent', sum(t.sent), sparkBars(t.sent, 'Emails sent per day, last 14 days'),
           'last 14 days · <b>' + (stats.outbox_approved || 0) + '</b> scheduled');
  const waiting = (stats.outbox_pending || 0) + (stats.needs_human || 0);
  const waitNote = [
    stats.outbox_pending ? stats.outbox_pending + ' to approve' : '',
    stats.needs_human ? stats.needs_human + ' handed to you' : '',
  ].filter(Boolean).join(' · ') || 'nothing to approve';
  const facts = document.getElementById('today-facts');
  if (facts) facts.innerHTML =
    '<span><b>' + (stats.companies || 0) + '</b> companies</span>' +
    '<span><b>' + (stats.unprofiled || 0) + '</b> sites not read yet</span>' +
    '<span><b>' + (stats.signals_confirmed || 0) + '</b> signals on</span>';

  el.innerHTML = '<div class="kpis">' +
    card('Contacts found', stats.prospects || 0, sparkBars(t.found, 'Contacts found per day, last 14 days'),
         '<b>+' + last7(t.found) + '</b> this week') +
    sent +
    card('Conversations', stats.open_conversations || 0, sparkBars(t.replies, 'New replies per day, last 14 days'),
         '<b>' + sum(t.replies) + '</b> new in 14 days') +
    card('Waiting on you', waiting, '', waitNote) +
  '</div>';
}

let _todayStats = {};
let _trend = null;

async function loadTrend() {
  const t = await api('/api/trend?days=14&tz=' + -new Date().getTimezoneOffset());
  if (t && Array.isArray(t.days)) { _trend = t; renderFigures(_todayStats); }
}

// Contacts by stage: one bar, one legend, from /api/stats.
async function loadFunnel() {
  const el = document.getElementById('today-figures');
  if (!el) return;
  const data = await api('/api/stats');
  if (!data) return;  // offline: keep the last numbers; Today's queue says so
  if (data.error) { el.innerHTML = '<p class="muted" style="font-size:13px">Couldn\'t read the pipeline.</p>'; return; }
  const total = (data.prospects || {}).total || 0;
  const pipe = data.pipeline || {};
  const stages = [
    ['To write', pipe.to_write || 0, 'c-accent-soft'],
    ['Contacted', pipe.contacted || 0, 'c-accent'],
    ['Replied', pipe.replied || 0, 'c-active'],
    ['Interested', pipe.interested || 0, 'c-good'],
    ['Ready to meet', pipe.ready_to_meet || 0, 'c-note'],
    ['Closed out', pipe.closed_out || 0, 'c-idle'],
  ];
  if (!total) {
    el.innerHTML = '<p class="muted" style="font-size:13px">No contacts yet. Scout adds them as it finds people.</p>';
    return;
  }
  el.innerHTML =
    '<div class="funnel-bar" role="img" aria-label="Contacts by stage">' +
      stages.filter(s => s[1] > 0).map(s =>
        '<span class="seg ' + s[2] + '" style="flex:' + s[1] + '" title="' + s[0] + ': ' + s[1] + '"></span>').join('') +
    '</div>' +
    '<div class="legend-rows">' + stages.map(s =>
      '<div class="legend-row"><span class="legend-key"><i class="' + s[2] + '"></i>' + s[0] + '</span>' +
      '<span class="legend-val">' + s[1] + '</span>' +
      '<span class="legend-pct">' + Math.round(100 * s[1] / total) + '%</span></div>'
    ).join('') + '</div>';
}

async function loadTodayActivity() {
  const el = document.getElementById('today-activity');
  if (!el) return;
  const data = await api('/api/activity');
  if (!Array.isArray(data)) return;  // offline: Today's queue says so
  // Heartbeats are noise here; the Activity tab keeps them.
  const shown = data.filter(a => a.agent !== 'main').slice(0, 8);
  if (!shown.length) {
    el.innerHTML = '<p class="muted" style="font-size:13px">' +
      'Nothing yet. Every action rFlow takes shows up here.</p>';
    return;
  }
  el.innerHTML = '<div class="timeline">' + shown.map(a =>
    '<div class="tl-item">' +
      '<span class="tl-time">' + relTime(a.created_at) + '</span>' +
      '<span class="tl-icon">' + icon(own(AGENT_ICONS, a.agent) || 'activity') + '</span>' +
      '<span class="tl-text">' + actionText(a) + '</span>' +
      '<span class="tl-agent">' + escHtml(a.agent) + '</span>' +
    '</div>').join('') + '</div>';
}

function navCount(id, n) {
  const el = document.getElementById(id);
  if (!el) return;
  el.textContent = n > 0 ? n : '';
  el.className = 'nav-count' + (n > 0 ? ' on' : '');
}

// Jump to a tab from a link that isn't itself a nav button.
function goTab(id) {
  const btns = [...document.querySelectorAll('nav button')];
  const btn = btns.find(b => (b.getAttribute('onclick') || '').includes("'" + id + "'"));
  showTab(id, btn);
}

async function loadRuns() {
  const el = document.getElementById('today-runs');
  const block = document.getElementById('today-runs-block');
  if (!el) return;
  const runs = await api('/api/runs');
  if (!Array.isArray(runs) || !runs.length) {
    if (block) block.style.display = 'none';
    el.innerHTML = '';
    return;
  }
  if (block) block.style.display = '';
  el.innerHTML = '<div class="runs">' + runs.slice(0, 5).map(r =>
    '<div class="run">' +
      '<span class="name">' + escHtml(r.stage) + '</span>' + badge(r.status) +
      '<span class="when">' + relTime(r.started_at) + '</span>' +
      '<span class="stats">' + (r.stage === 'profile'
        ? (r.attempted || 0) + ' attempted · ' + (r.succeeded || 0) + ' completed · ' +
          (r.failed || 0) + ' failed · ' + (r.review || 0) + ' review · '
        : (r.records || 0) + ' records · ') +
        (r.cost_usd ? '$' + Number(r.cost_usd).toFixed(4) : 'free') + '</span>' +
    '</div>').join('') + '</div>';
}

// ── Setup checklist (lives on Today, and disappears once it's done) ──

// Shown once after an upgrade from Harvey moved this install's files.
async function loadRenameNotice() {
  const el = document.getElementById('today-renamed');
  if (!el) return;
  const data = await api('/api/rename-notice');
  if (!data || !data.show) { el.innerHTML = ''; return; }
  el.innerHTML =
    '<div class="card rename-card">' +
      '<div><h3>Harvey is now rFlow</h3>' +
        '<p class="muted">Same project, new name. Your settings, data and sign-in came with you. ' +
        'The <code>harvey</code> command still works for now; use <code>rflow</code> from here on.</p></div>' +
      '<div class="rename-actions">' +
        '<a class="btn btn-ghost" href="https://github.com/ethanplusai/rflow#upgrading-from-harvey" target="_blank" rel="noopener">What changed</a>' +
        '<button class="btn btn-secondary" onclick="dismissRenameNotice()">Got it</button>' +
      '</div></div>';
}

async function dismissRenameNotice() {
  document.getElementById('today-renamed').innerHTML = '';
  await api('/api/rename-notice/dismiss', {method: 'POST'});
}

async function loadSetupStatus() {
  const el = document.getElementById('today-setup');
  if (!el) return;
  const data = await api('/api/setup-status');
  if (!data || !data.checks) { el.innerHTML = ''; return; }

  const pct = data.percent || 0;
  // Finished setup disappears completely rather than greeting you forever.
  if (pct === 100) { el.innerHTML = ''; return; }

  // The first unfinished required step is the one to do now.
  const next = data.checks.find(c => c.required && !c.done);
  const renderCheck = (c, optional) =>
    '<div class="check-item' + (c === next ? ' current' : '') + '">' +
      (c.done ? '<span class="check-icon done">' + icon('check') + '</span>'
              : '<span class="check-icon pending"></span>') +
      '<div class="check-info">' +
        '<div class="check-label ' + (c.done ? 'done' : '') + '">' + escHtml(c.label) +
          (optional ? '<span class="optional-tag">optional</span>' : '') + '</div>' +
        (!c.done ? '<div class="check-help">' + escHtml(c.help) + '</div>' : '') +
        (!c.done && c.id === 'warmup_service' ? warmupServiceActions(c) : '') +
      '</div></div>';

  const required = data.checks.filter(c => c.required);
  const optional = data.checks.filter(c => !c.required);
  const done = required.filter(c => c.done).length;

  el.innerHTML =
    '<div class="card setup-card">' +
      '<div class="setup-head"><div><h3>Finish setting up rFlow</h3>' +
        '<p class="muted">rFlow starts finding prospects and sending once these are done.</p></div>' +
        '<span class="setup-pct">' + done + ' of ' + required.length + ' done</span></div>' +
      '<div class="bar thick" style="margin-bottom:8px"><span style="width:' + pct + '%;background:var(--accent)"></span></div>' +
      required.map(c => renderCheck(c, false)).join('') +
      (optional.length
        ? '<details style="margin-top:10px"><summary class="muted" ' +
          'style="font-size:12px">' + optional.length + ' optional</summary>' +
          '<div style="margin-top:6px">' +
          optional.map(c => renderCheck(c, true)).join('') + '</div></details>'
        : '') +
    '</div>';
}

// The warmup step: get TrulyInbox, paste its key, or say you use another service.
function warmupServiceActions(c) {
  return '<div class="btn-group warmup-actions">' +
      '<a class="btn btn-primary btn-sm" href="' + safeHref(c.link) + '" target="_blank" ' +
        'rel="noopener sponsored">Get TrulyInbox</a>' +
      '<input class="form-input" id="trulyinbox-key" type="password" autocomplete="off" ' +
        'placeholder="Paste your TrulyInbox API key" aria-label="TrulyInbox API key" ' +
        'onkeydown="if (event.key === \'Enter\') connectTrulyInbox()">' +
      '<button class="btn btn-secondary btn-sm" id="trulyinbox-go" onclick="connectTrulyInbox()">Connect</button>' +
      '<button class="btn btn-ghost btn-sm" onclick="useOtherWarmup()">I use another service</button>' +
    '</div>';
}

async function connectTrulyInbox() {
  const input = document.getElementById('trulyinbox-key');
  const go = document.getElementById('trulyinbox-go');
  if (!input || !input.value.trim()) return;
  if (go) go.disabled = true;
  const data = await api('/api/trulyinbox/connect', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({key: input.value.trim()}),
  });
  if (go) go.disabled = false;
  if (data && data.success) {
    input.value = '';
    showToast(data.message || 'TrulyInbox connected', 'success');
    loadSetupStatus();
  } else {
    showToast((data && data.message) || 'Could not connect TrulyInbox', 'error');
  }
}

async function useOtherWarmup() {
  const data = await api('/api/trulyinbox/other', {method: 'POST'});
  if (data && data.success) loadSetupStatus();
}

// ── Signals: rFlow proposes, you confirm ──

async function loadSignals() {
  const data = await api('/api/signals');
  const sumEl = document.getElementById('signals-summary');
  const grpEl = document.getElementById('signals-groups');
  if (!data || data.error) { grpEl.innerHTML = offlineState(); sumEl.innerHTML = ''; return; }
  _signals = data;

  const s = data.summary || {};
  navCount('nav-signals', s.proposed || 0);
  const parts = [['Confirmed', s.confirmed || 0, 'c-good'], ['Waiting on you', s.proposed || 0, 'c-wait'],
                 ['Turned off', s.rejected || 0, 'c-idle']];
  const all = parts.reduce((x, p) => x + p[1], 0) || 1;
  sumEl.innerHTML = '<div class="card sig-summary"><div class="funnel-bar">' +
    parts.filter(p => p[1]).map(p => '<span class="seg ' + p[2] + '" style="flex:' + p[1] + '"></span>').join('') +
    '</div><div class="funnel-legend">' + parts.map(p =>
      '<div class="legend-item"><span class="legend-key"><i class="' + p[2] + '"></i>' + p[0] + '</span>' +
      '<span class="legend-val">' + p[1] + '<small>' + Math.round(100 * p[1] / all) + '%</small></span></div>'
    ).join('') + '</div></div>';

  grpEl.innerHTML = (data.groups || []).map(g => {
    // Only the undecided ones: "Confirm all" must never re-enable a signal
    // you turned off (or "Skip all" turn off one you confirmed).
    const pending = escHtml(JSON.stringify(g.signals.filter(x => x.status === 'proposed').map(x => x.code)));
    const undecided = g.signals.filter(x => x.status === 'proposed').length;
    return '<div class="sig-group">' +
      '<div class="sig-group-head"><div>' +
        '<h3>' + escHtml(g.label) + '</h3><p>' + escHtml(g.blurb) + '</p>' +
      '</div>' +
      (undecided
        ? '<div style="display:flex;gap:6px;flex-shrink:0">' +
            '<button class="btn btn-primary btn-sm" onclick="setSignals(' + pending +
              ', \'confirmed\')">Confirm all ' + undecided + '</button>' +
            '<button class="btn btn-secondary btn-sm" onclick="setSignals(' + pending +
              ', \'rejected\')">Skip all ' + undecided + '</button>' +
          '</div>'
        : '') +
      '</div>' +
      '<div class="card flush">' + g.signals.map(sigRow).join('') + '</div>' +
    '</div>';
  }).join('');

  renderCohortBuilder();
}

function sigRow(sig) {
  const free = /free|included/i.test(sig.cost_note || '');
  const costCls = free ? 'free' : (/\$/.test(sig.cost_note || '') ? 'paid' : '');
  const seen = sig.companies
    ? '<span class="cost-chip">seen on ' + sig.companies +
      (sig.companies === 1 ? ' company' : ' companies') + ' so far</span>' : '';
  const floor = sig.confidence_floor > 0
    ? '<span class="cost-chip">only recorded above ' +
      Math.round(sig.confidence_floor * 100) + '% confidence</span>' : '';

  const decide = sig.status === 'confirmed'
    ? '<button class="btn btn-secondary btn-sm" onclick="setSignals([' + jsq(sig.code) +
        '],\'rejected\')">Turn off</button>'
    : sig.status === 'rejected'
      ? '<button class="btn btn-secondary btn-sm" onclick="setSignals([' + jsq(sig.code) +
          '],\'confirmed\')">Turn on</button>'
      : '<button class="btn btn-primary btn-sm" onclick="setSignals([' + jsq(sig.code) +
          '],\'confirmed\')">Confirm</button>' +
        '<button class="btn btn-secondary btn-sm" onclick="setSignals([' + jsq(sig.code) +
          '],\'rejected\')">Skip</button>';

  return '<div class="sig-row ' + (sig.status === 'rejected' ? 'rejected' : '') + '">' +
    '<div class="sig-main">' +
      '<div class="sig-label">' + escHtml(sig.label || sig.code) +
        '<span class="sig-code">' + escHtml(sig.code) + '</span></div>' +
      '<div class="sig-desc">' + escHtml(sig.description) + '</div>' +
      '<div class="sig-meta">' +
        '<span class="cost-chip ' + costCls + '">' + escHtml(sig.cost_note || 'cost unknown') + '</span>' +
        floor + seen + badge(sig.status) +
      '</div>' +
    '</div>' +
    '<div class="sig-decide">' + decide + '</div>' +
  '</div>';
}

async function setSignals(codes, status) {
  const data = await api('/api/signals/status', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({codes: codes, status: status}),
  });
  if (data && data.success) {
    showToast(
      status === 'confirmed'
        ? 'Confirmed ' + data.changed + ' signal' + (data.changed === 1 ? '' : 's') +
          ' — rFlow will collect ' + (data.changed === 1 ? 'it' : 'them') + ' from now on.'
        : data.changed + ' signal' + (data.changed === 1 ? '' : 's') + ' turned off.',
      'success');
  } else {
    showToast(failMsg(data, 'Could not update that signal.'), 'error');
  }
  loadSignals();
}

// ── Discover: pick a source, price it, then run it ──

let _provider = null;
let _discoverPoll = null;

async function loadDiscoverProviders() {
  const el = document.getElementById('discover-providers');
  const data = await api('/api/discover/providers');
  if (!data || !data.providers) { el.innerHTML = offlineState(); return; }

  _provider = _provider || data.selected || data.default;
  el.innerHTML = '<div class="prov-grid">' + data.providers.map(p => {
    const ready = p.configured
      ? '<span class="badge t-good">ready</span>'
      : '<span class="badge t-waiting">needs a key</span>';
    return '<div class="prov-card ' + (p.key === _provider ? 'selected' : '') +
      '" onclick="pickProvider(' + jsq(p.key) + ')">' +
      '<div class="prov-head"><h3>' + escHtml(p.label) + '</h3>' + ready + '</div>' +
      '<div class="blurb">' + escHtml(p.blurb) + '</div>' +
      '<div class="row"><span class="k">Cost</span><span class="v">' +
        escHtml(p.cost_note) + '</span></div>' +
      '<div class="row"><span class="k">Free</span><span class="v">' +
        escHtml(p.free_tier) + '</span></div>' +
      (p.needs_key
        ? '<div class="row"><span class="k">Setup</span><span class="v">' +
          escHtml(p.env_keys.join(', ')) + ' in .env &middot; ' +
          '<a href="' + safeHref(p.signup_url) + '" target="_blank" rel="noopener noreferrer">get a key</a>' +
          '</span></div>'
        : '') +
      (p.caveat ? '<div class="caveat">' + escHtml(p.caveat) + '</div>' : '') +
    '</div>';
  }).join('') + '</div>';

  const running = data.running;
  // Reading sites can't be stopped part-way; only a discovery run can.
  document.getElementById('disc-stop').style.display = running && data.running_kind !== 'profile' ? '' : 'none';
  renderProfileCard(data.unprofiled || 0, running);
  if (running && !_discoverPoll) {
    _discoverPoll = setInterval(loadDiscoverProviders, 4000);
  } else if (!running && _discoverPoll) {
    clearInterval(_discoverPoll);
    _discoverPoll = null;
    // A finished run leaves the button stuck on "Running…" otherwise.
    const btn = document.getElementById('disc-run');
    btn.disabled = true;
    btn.textContent = 'Estimate first';
    const report = data.last_report || {};
    const problems = (report.errors || []).length ||
      ['failed', 'partial', 'cancelled'].includes((report.profile_outcomes || {}).status);
    showToast(problems ? 'Finished with failures or items needing review.' :
      (data.running_kind === 'profile' ? 'Finished reading websites.' : 'Discovery finished.'),
      problems ? 'error' : 'success');
  }
  renderDiscoverResult(data.last_report, running);
}

function pickProvider(key) {
  _provider = key;
  document.getElementById('disc-run').disabled = true;
  document.getElementById('disc-run').textContent = 'Estimate first';
  document.getElementById('discover-estimate').innerHTML = '';
  loadDiscoverProviders();
}

function discoverBody() {
  const raw = document.getElementById('disc-cities').value.trim();
  return {
    provider: _provider,
    // Semicolons or newlines, never commas: "Denver, CO" is one city.
    cities: raw ? raw.split(/[;\n]/).map(c => c.trim()).filter(Boolean) : [],
    depth: Number(document.getElementById('disc-depth').value) || 30,
    limit: Number(document.getElementById('disc-limit').value) || 100,
    max_spend: Number(document.getElementById('disc-cap').value) || 1,
    preset: (document.getElementById('disc-preset') || {}).value || '',
  };
}

async function estimateDiscovery() {
  const el = document.getElementById('discover-estimate');
  el.innerHTML = '<p class="muted" style="font-size:13px">Pricing it…</p>';
  const data = await api('/api/discover/estimate', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(discoverBody()),
  });
  if (!data || data.error) {
    el.innerHTML = '<div class="test-result error">' +
      escHtml((data && data.error) || 'Could not estimate.') + '</div>';
    return;
  }

  const cap = discoverBody().max_spend;
  const over = data.estimated_cost > cap;
  el.innerHTML = '<div class="estimate-box">' +
    '<div class="amount ' + (data.free ? 'free' : 'paid') + '">' +
      (data.free ? 'Free' : '$' + data.estimated_cost.toFixed(4)) + '</div>' +
    '<div class="muted" style="font-size:13px;margin-top:2px">' +
      data.query_count + ' quer' + (data.query_count === 1 ? 'y' : 'ies') +
      (data.free ? '' : ' &middot; cap is $' + cap.toFixed(2)) + '</div>' +
    (over ? '<div class="test-result error" style="margin-top:12px">' +
      'Over your cap. Raise the cap or narrow the search.</div>' : '') +
    '<div class="query-list">' +
      data.queries.slice(0, 40).map(escHtml).join('<br>') +
      (data.queries.length > 40 ? '<br>… and ' + (data.queries.length - 40) + ' more' : '') +
    '</div></div>';

  const btn = document.getElementById('disc-run');
  btn.disabled = over;
  btn.textContent = over ? 'Over cap'
    : (data.free ? 'Run — free' : 'Run — spend up to $' + data.estimated_cost.toFixed(2));
}

async function runDiscovery() {
  const btn = document.getElementById('disc-run');
  btn.disabled = true;
  btn.textContent = 'Running…';
  const data = await api('/api/discover/run', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(discoverBody()),
  });
  if (data && data.success) {
    showToast('Discovery started — ' + data.queries + ' queries.', 'success');
  } else {
    showToast((data && data.message) || 'Could not start.', 'error');
    btn.disabled = false;
  }
  loadDiscoverProviders();
}

async function stopDiscovery() {
  const data = await api('/api/discover/stop', {method: 'POST'});
  showToast(data && data.success ? 'Stopping after the current query.'
                                 : failMsg(data, 'Could not stop.'), data && data.success ? 'success' : 'error');
  loadDiscoverProviders();
}

// ── Discovery Engine 2.0 frontend ──────────────────────────────────

let _discovery2Poll = null;

async function loadDiscoveryMetrics() {
  const el = document.getElementById('discovery-metrics');
  const data = await api('/api/discovery/metrics');
  if (!data) { el.innerHTML = offlineState(); return; }
  const cats = data.categories || 0;
  const score = data.average_score || 0;
  el.innerHTML = '<div class="metrics-row">' +
    '<div class="metric-card"><div class="metric-value">' + (data.discovered_today || 0) + '</div><div class="metric-label">Discovered today</div></div>' +
    '<div class="metric-card"><div class="metric-value">' + (data.eligible_prospects || 0) + '</div><div class="metric-label">Eligible prospects</div></div>' +
    '<div class="metric-card"><div class="metric-value">' + score.toFixed(1) + '</div><div class="metric-label">Avg ICP score</div></div>' +
    '<div class="metric-card"><div class="metric-value">' + cats + '</div><div class="metric-label">ICP categories</div></div>' +
    '</div>';
}

async function loadDiscoveryProviderHealth() {
  const el = document.getElementById('discovery-provider-health');
  const data = await api('/api/discovery/provider-health');
  if (!data || !data.providers) { el.innerHTML = offlineState(); return; }
  const provs = data.providers;
  const rows = Object.keys(provs).map(k => {
    const h = provs[k];
    const status = h.status || h.health || 'unknown';
    const badge = status === 'healthy' ? 't-good' : (status === 'degraded' ? 't-waiting' : 't-bad');
    return '<div class="prov-card">' +
      '<div class="prov-head"><h3>' + escHtml(k) + '</h3><span class="badge ' + badge + '">' + escHtml(status) + '</span></div>' +
      (h.last_checked ? '<div class="row"><span class="k">Checked</span><span class="v">' + escHtml(h.last_checked) + '</span></div>' : '') +
      (h.error ? '<div class="caveat">' + escHtml(h.error) + '</div>' : '') +
      '</div>';
  }).join('');
  el.innerHTML = '<div class="prov-grid">' + rows + '</div>';
}

async function loadDiscoveryCategories() {
  const el = document.getElementById('discovery-categories');
  const data = await api('/api/discovery/categories');
  if (!data || !data.categories) { el.innerHTML = offlineState(); return; }
  el.innerHTML = '<div class="cat-grid">' + data.categories.map(c => {
    const priBadge = c.priority === 'high' ? 't-good' : (c.priority === 'medium' ? 't-waiting' : 't-muted');
    return '<div class="cat-card">' +
      '<div class="cat-head"><h3>' + escHtml(c.name) + '</h3><span class="badge ' + priBadge + '">' + escHtml(c.priority) + '</span></div>' +
      '<div class="row"><span class="k">Appointment-relevant</span><span class="v">' + (c.appointment_relevant ? 'yes' : 'no') + '</span></div>' +
      '<div class="row"><span class="k">Phone-relevant</span><span class="v">' + (c.phone_relevant ? 'yes' : 'no') + '</span></div>' +
      '<div class="row"><span class="k">Terms</span><span class="v">' + escHtml((c.search_terms || []).join(', ')) + '</span></div>' +
      '</div>';
  }).join('') + '</div>';
}

async function loadDiscoveryScores() {
  const el = document.getElementById('discovery-scores');
  const minScore = Number(document.getElementById('disc2-min-score').value) || 0;
  const limit = Number(document.getElementById('disc2-limit').value) || 20;
  const data = await api('/api/discovery/scores?min_score=' + minScore + '&limit=' + limit);
  if (!data || !data.scores) { el.innerHTML = offlineState(); return; }
  if (!data.scores.length) { el.innerHTML = emptyState('🔍', 'No scored companies above ' + minScore); return; }
  let html = '<table><thead><tr>' +
    '<th>Company</th><th>City</th><th>Score</th><th>ICP fit</th><th>Appointment</th><th>Contact</th><th>Website</th><th>Quality</th>' +
    '</tr></thead><tbody>';
  html += data.scores.map(s => {
    const comp = s.company || {};
    return '<tr>' +
      '<td>' + escHtml(comp.name || '') + '</td>' +
      '<td>' + escHtml(comp.city || '') + '</td>' +
      '<td><strong>' + (s.total_score || 0).toFixed(0) + '</strong></td>' +
      '<td>' + (s.icp_fit || 0).toFixed(0) + '</td>' +
      '<td>' + (s.appointment_relevance || 0).toFixed(0) + '</td>' +
      '<td>' + (s.contact_availability || 0).toFixed(0) + '</td>' +
      '<td>' + (s.website_quality || 0).toFixed(0) + '</td>' +
      '<td>' + escHtml(comp.website || '') + '</td>' +
      '</tr>';
  }).join('');
  html += '</tbody></table>';
  el.innerHTML = html;
}

async function runDiscoveryCycle() {
  const btn = document.getElementById('disc2-run');
  const resultEl = document.getElementById('discovery-cycle-result');
  btn.disabled = true;
  btn.textContent = 'Running…';
  resultEl.innerHTML = '<p class="muted" style="font-size:13px">Running discovery cycle…</p>';
  const body = {
    locations: document.getElementById('disc2-locations').value.trim() || 'Praha, Czech Republic',
    max_companies: Number(document.getElementById('disc2-max-companies').value) || 50,
  };
  const data = await api('/api/discovery/run-cycle', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(body),
  });
  btn.disabled = false;
  btn.textContent = 'Run cycle';
  if (data && !data.error) {
    resultEl.innerHTML = '<div class="test-result success">Cycle complete: ' +
      (data.companies_discovered || 0) + ' discovered, ' +
      (data.companies_scored || 0) + ' scored, ' +
      (data.new_eligible || 0) + ' new eligible.</div>';
    loadDiscoveryMetrics();
    loadDiscoveryScores();
  } else {
    resultEl.innerHTML = '<div class="test-result error">' +
      escHtml((data && data.error) || 'Could not run cycle.') + '</div>';
  }
}

async function stopDiscoveryCycle() {
  const data = await api('/api/discover/stop', {method: 'POST'});
  showToast(data && data.success ? 'Stop signal sent.' : 'Could not stop.');
}

// Companies found but not looked at: reading their sites is free and
// model-free, and it is what makes an email specific.
function renderProfileCard(pending, running) {
  const el = document.getElementById('discover-profile');
  if (!el) return;
  if (!pending) { el.innerHTML = ''; return; }
  el.innerHTML = '<div class="subhead">Read websites</div><div class="card"><div class="queue-item good" style="padding:0;border:0;box-shadow:none">' +
    '<div class="qtext"><div class="qtitle">' + pending + ' compan' + (pending === 1 ? 'y' : 'ies') +
    ' not looked at yet</div><div class="qdetail">Free, no account needed. rFlow reads each site for ' +
    'who their agency is, what they are missing, and whether they run ads. Up to 200 per run.</div></div>' +
    '<button class="btn btn-primary btn-sm" onclick="runProfile(this)"' + (running ? ' disabled' : '') + '>' +
    (running ? 'Busy…' : 'Read their sites') + '</button></div></div>';
}

// ── Sales Operations Dashboard ─────────────────────────────────────

async function loadSalesDashboard() {
  await Promise.all([
    loadNewEmailsCard(),
    loadFollowupsCard(),
    loadDiscoveryCard(),
    loadSalesPerformanceCard(),
    loadSystemHealthCard(),
    loadRecentActivityCard(),
  ]);
}

async function loadNewEmailsCard() {
  const el = document.getElementById('ne-metrics');
  const badge = document.getElementById('ne-status-badge');
  const data = await api('/api/dashboard/new-emails');
  if (!data || data.error) {
    el.innerHTML = '<div class="metric-card"><div class="metric-value">—</div><div class="metric-label">Chyba dat</div></div>';
    badge.textContent = 'chyba';
    badge.className = 'badge';
    return;
  }
  badge.textContent = 'aktivní';
  badge.className = 'badge';

  document.getElementById('ne-sent-today').textContent = data.sent_today ?? 0;
  document.getElementById('ne-daily-target').textContent = data.daily_target ?? 0;
  document.getElementById('ne-remaining').textContent = data.remaining_capacity ?? 0;
  document.getElementById('ne-approved').textContent = data.approved_drafts ?? 0;
  document.getElementById('ne-pending').textContent = data.pending_drafts ?? 0;
  document.getElementById('ne-failed').textContent = data.failed_sends ?? 0;
}

async function loadFollowupsCard() {
  const el = document.getElementById('fu-metrics');
  const badge = document.getElementById('fu-status-badge');
  const nextEl = document.getElementById('fu-next');
  const data = await api('/api/dashboard/followups');
  if (!data || data.error) {
    el.innerHTML = '<div class="metric-card"><div class="metric-value">—</div><div class="metric-label">Chyba dat</div></div>';
    badge.textContent = 'chyba';
    badge.className = 'badge';
    return;
  }
  badge.textContent = 'aktivní';
  badge.className = 'badge';

  document.getElementById('fu-sent-today').textContent = data.sent_today ?? 0;
  document.getElementById('fu-scheduled-today').textContent = data.scheduled_today ?? 0;
  document.getElementById('fu-scheduled-24h').textContent = data.scheduled_next_24h ?? 0;
  document.getElementById('fu-pending').textContent = data.total_pending ?? 0;
  document.getElementById('fu-overdue').textContent = data.overdue ?? 0;
  document.getElementById('fu-cancelled').textContent = data.cancelled ?? 0;

  const next = data.next_scheduled ? new Date(data.next_scheduled).toLocaleString('cs-CZ') : '—';
  nextEl.innerHTML = '<strong>Nejbližší follow-up:</strong> ' + next;
}

async function loadDiscoveryCard() {
  const el = document.getElementById('disc-metrics');
  const badge = document.getElementById('disc-status-badge');
  const providersEl = document.getElementById('disc-provider-health');
  const data = await api('/api/dashboard/discovery-summary');
  if (!data || data.error) {
    el.innerHTML = '<div class="metric-card"><div class="metric-value">—</div><div class="metric-label">Chyba dat</div></div>';
    badge.textContent = 'chyba';
    badge.className = 'badge';
    return;
  }
  badge.textContent = 'aktivní';
  badge.className = 'badge';

  document.getElementById('disc-discovered-today').textContent = data.discovered_today ?? 0;
  document.getElementById('disc-researched').textContent = data.researched ?? 0;
  document.getElementById('disc-eligible').textContent = data.eligible_prospects ?? 0;
  document.getElementById('disc-missing-contact').textContent = data.missing_contact_info ?? 0;
  document.getElementById('disc-duplicates').textContent = data.duplicates ?? 0;

  const provs = data.provider_health || {};
  const rows = Object.keys(provs).map(k => {
    const h = provs[k];
    const status = h.status || h.health || 'unknown';
    const dotClass = status === 'healthy' ? 'ok' : (status === 'degraded' ? 'warn' : 'bad');
    return '<div class="sp-provider-row"><span>' + escHtml(k) + '</span><span class="health-dot ' + dotClass + '"></span><span>' + escHtml(status) + '</span></div>';
  }).join('');
  providersEl.innerHTML = '<div class="sp-provider">Poskytovatelé: ' + (rows || '<span class="muted">žádná data</span>') + '</div>';
}

async function loadSalesPerformanceCard() {
  const el = document.getElementById('sp-metrics');
  const badge = document.getElementById('sp-status-badge');
  const scenariosEl = document.getElementById('sp-scenarios');
  const data = await api('/api/dashboard/sales-performance');
  if (!data || data.error) {
    el.innerHTML = '<div class="metric-card"><div class="metric-value">—</div><div class="metric-label">Chyba dat</div></div>';
    badge.textContent = 'chyba';
    badge.className = 'badge';
    return;
  }
  badge.textContent = 'aktivní';
  badge.className = 'badge';

  document.getElementById('sp-replies').textContent = data.replies ?? 0;
  document.getElementById('sp-positive').textContent = data.positive_replies ?? 0;
  document.getElementById('sp-meetings').textContent = data.meetings ?? 0;
  document.getElementById('sp-bounce-rate').textContent = (data.bounce_rate_percent ?? 0) + '%';
  document.getElementById('sp-sent-7d').textContent = data.sent_7d ?? 0;
  document.getElementById('sp-sent-30d').textContent = data.sent_30d ?? 0;

  const scen = data.scenarios || [];
  scenariosEl.innerHTML = '<div class="subhead">Podle prodejního scénáře</div>' +
    (scen.length ? '<div class="scenario-row"><strong>Scénář</strong><span>Prospecti / Emaily</span></div>' +
    scen.map(s => '<div class="scenario-row"><span>' + escHtml(s.scenario) + '</span><span>' + s.prospects + ' / ' + s.emails + '</span></div>').join('') :
    '<div class="muted">Žádná attribuce scénářů</div>');
}

async function loadSystemHealthCard() {
  const badge = document.getElementById('sh-status-badge');
  const data = await api('/api/dashboard/system-health');
  if (!data || data.error) {
    badge.textContent = 'chyba';
    badge.className = 'badge';
    return;
  }
  badge.textContent = 'aktivní';
  badge.className = 'badge';

  const setHealth = (id, val, ok) => {
    const dot = document.getElementById(id);
    const txt = document.getElementById(id.replace('-dot', '-val'));
    if (dot) dot.className = 'health-dot ' + (ok ? 'ok' : 'bad');
    if (txt) txt.textContent = val;
  };

  setHealth('sh-claude-dot', data.claude_sonnet || '—', data.claude_sonnet === 'configured');
  setHealth('sh-cli-dot', data.claude_code_cli || '—', data.claude_code_cli === 'authenticated');
  setHealth('sh-smtp-dot', data.zoho_smtp || '—', data.zoho_smtp === 'healthy');
  setHealth('sh-imap-dot', data.zoho_imap || '—', data.zoho_imap === 'healthy');
  setHealth('sh-runtime-dot', data.autonomous_runtime || 'stopped', data.autonomous_runtime !== 'stopped');
  setHealth('sh-workers-dot', (data.workers && data.workers.length) || 0, true);
  setHealth('sh-scheduler-dot', data.scheduler || 'stopped', data.scheduler === 'active');
  setHealth('sh-db-dot', data.database || '—', data.database === 'healthy');

  const provsEl = document.getElementById('sh-discovery-providers');
  const provs = data.discovery_providers || {};
  const rows = Object.keys(provs).map(k => {
    const h = provs[k];
    const status = h.status || h.health || 'unknown';
    const dotClass = status === 'healthy' ? 'ok' : (status === 'degraded' ? 'warn' : 'bad');
    return '<div class="sp-provider-row"><span>' + escHtml(k) + '</span><span class="health-dot ' + dotClass + '"></span><span>' + escHtml(status) + '</span></div>';
  }).join('');
  provsEl.innerHTML = '<div class="sp-provider">Discovery poskytovatelé: ' + (rows || '<span class="muted">žádná data</span>') + '</div>';
}

async function loadRecentActivityCard() {
  const el = document.getElementById('ra-list');
  const badge = document.getElementById('ra-status-badge');
  const data = await api('/api/dashboard/recent-activity?limit=20');
  if (!data || data.error || !data.activities || !data.activities.length) {
    el.innerHTML = '<div class="activity-item empty-state">Žádná nedávná aktivita</div>';
    badge.textContent = 'prázdné';
    badge.className = 'badge';
    return;
  }
  badge.textContent = 'aktivní';
  badge.className = 'badge';

  el.innerHTML = data.activities.map(a => {
    const time = a.timestamp ? new Date(a.timestamp).toLocaleString('cs-CZ') : '—';
    const statusClass = a.status === 'sent' ? 'good' : (a.status === 'failed' ? 'bad' : 'muted');
    return '<div class="activity-item">' +
      '<span class="activity-time">' + escHtml(time) + '</span>' +
      '<span class="activity-type">' + escHtml(a.type) + '</span>' +
      '<span class="activity-action">' + escHtml(a.action) + '</span>' +
      (a.details ? '<span class="activity-details">' + escHtml(a.details) + '</span>' : '') +
      '<span class="activity-status" style="color:var(--' + statusClass + ')">' + escHtml(a.status || '') + '</span>' +
      '</div>';
  }).join('');
}

async function runProfile(btn) {
  btn.disabled = true;
  btn.textContent = 'Starting…';
  const data = await api('/api/profile/run', {method: 'POST'});
  if (data && data.success) {
    showToast(data.pending ? 'Reading ' + Math.min(data.pending, 200) + ' websites.' : 'Every site is already read.', 'success');
    if (data.pending && !_discoverPoll) _discoverPoll = setInterval(loadDiscoverProviders, 4000);
  } else {
    showToast(failMsg(data, 'Could not start.'), 'error');
  }
  loadDiscoverProviders();
}

function renderDiscoverResult(report, running) {
  const el = document.getElementById('discover-result');
  if (running) {
    el.innerHTML = '<div class="card"><h2>Running…</h2>' +
      '<p class="muted" style="font-size:13px">rFlow is working through the ' +
      'queries. Results land in Companies, and the run log is on Today.</p></div>';
    return;
  }
  if (!report) { el.innerHTML = ''; return; }

  const stat = (label, value, tone) =>
    '<div class="stat-card"><div class="label">' + label + '</div>' +
    '<div class="value"' + (tone ? ' style="color:var(--' + tone + ')"' : '') + '>' +
    value + '</div></div>';

  if (report.profiled_companies !== undefined && report.new_companies === undefined) {
    el.innerHTML = '<div class="subhead">Last run</div><div class="stats-grid">' +
      stat('Websites attempted', report.profiled_companies || 0, 'accent') +
      stat('Completed', (report.profile_outcomes || {}).succeeded || 0) +
      stat('Failed', (report.profile_outcomes || {}).failed || 0) +
      stat('Need review', (report.profile_outcomes || {}).review || 0) +
      stat('Facts recorded', report.profile_observations || 0) +
      stat('Cost', 'free') + '</div>' +
      ((report.profile_outcomes || {}).error ? '<div class="test-result error">' +
        escHtml(report.profile_outcomes.error) + '</div>' : '') +
      (report.stopped ? '<div class="test-result error" style="margin-top:14px">Stopped early: ' + escHtml(report.stopped) + '</div>' : '');
    return;
  }
  el.innerHTML = '<div class="subhead">Last run</div>' +
    '<div class="stats-grid">' +
      stat('New companies', report.new_companies || 0, 'accent') +
      stat('Already known', report.known_companies || 0) +
      stat('Observations', report.observations || 0) +
      stat('Filtered as junk', report.junk || 0) +
      stat('Need review', report.review || 0) +
      (report.profiled_companies ? stat('Websites attempted', report.profiled_companies) : '') +
      (report.provider === 'serper'
        ? stat('Query cost estimate (not billing)', '$' + Number(report.consumed_cost_estimate || 0).toFixed(4))
        : stat('Actual cost', report.actual_cost ? '$' + report.actual_cost.toFixed(4) : 'free')) +
    '</div>' +
    (report.stopped ? '<div class="test-result error" style="margin-top:14px">' +
      'Stopped early: ' + escHtml(report.stopped) + '</div>' : '') +
    ((report.errors || []).length
      ? '<div class="card" style="margin-top:14px"><h2>Problems</h2>' +
        (report.errors || []).slice(0, 8).map(e =>
          '<div class="check-help">' + escHtml(e) + '</div>').join('') + '</div>'
      : '');
}

// ── Cohort builder: a prospect list is a query ──

let _cohort = { require: new Set(), exclude: new Set(), ranges: {} };
let _cohortOffset = 0;
let _cohortGeneration = 0;
const COHORT_PAGE = 50;

function renderCohortBuilder() {
  const el = document.getElementById('cohort-builder');
  if (!el || !_signals) return;

  const confirmed = (_signals.groups || [])
    .flatMap(g => g.signals)
    .filter(s => s.status === 'confirmed');

  if (!confirmed.length) {
    el.innerHTML = '<p class="muted" style="font-size:13px">' +
      'Confirm some signals above and they become the building blocks here.</p>';
    document.getElementById('cohort-result').innerHTML = '';
    return;
  }

  const col = (title, key, hint) =>
    '<div><div class="subhead" style="margin-top:0">' + title +
      ' <span class="muted" style="font-weight:400;text-transform:none;letter-spacing:0">' +
      hint + '</span></div><div class="cohort-grid">' +
    confirmed.map(s =>
      '<label class="cohort-pick"><input type="checkbox" ' +
        (_cohort[key].has(s.code) ? 'checked ' : '') +
        'onchange="toggleCohort(\'' + key + '\',' + jsq(s.code) + ',this.checked)">' +
        '<span>' + escHtml(s.label || s.code) + '</span>' +
        '<span class="n">' + (s.companies || 0) + '</span></label>'
    ).join('') + '</div></div>';

  // Numeric signals (ranks, ratings) take a range: "organic rank 11-30".
  const numeric = confirmed.filter(s => s.value_type === 'num');
  const bound = (code, side) => {
    const v = (_cohort.ranges[code] || {})[side];
    return '<input type="number" class="cohort-bound" placeholder="' + side + '" ' +
      'value="' + (v === undefined || v === null ? '' : escHtml(String(v))) + '" ' +
      'aria-label="' + escHtml(code) + ' ' + side + '" ' +
      'onchange="setCohortRange(' + jsq(code) + ',' + jsq(side) + ',this.value)">';
  };
  const rangeCol = numeric.length ?
    '<div style="height:18px"></div><div><div class="subhead" style="margin-top:0">In range ' +
      '<span class="muted" style="font-weight:400;text-transform:none;letter-spacing:0">' +
      '&mdash; e.g. organic rank 11 to 30; leave a side blank for no limit</span></div>' +
      '<div class="cohort-grid">' +
      numeric.map(s =>
        '<div class="cohort-pick cohort-range"><span>' + escHtml(s.label || s.code) + '</span>' +
          bound(s.code, 'min') + '<span class="muted">to</span>' + bound(s.code, 'max') + '</div>'
      ).join('') + '</div></div>' : '';

  el.innerHTML = col('Must have', 'require', '&mdash; every company in the cohort carries all of these') +
    '<div style="height:18px"></div>' +
    col('Must not have', 'exclude', '&mdash; disqualifiers') + rangeCol;
}

function setCohortRange(code, side, value) {
  const r = _cohort.ranges[code] || {min: null, max: null};
  r[side] = value === '' || isNaN(Number(value)) ? null : Number(value);
  if (r.min === null && r.max === null) delete _cohort.ranges[code];
  else _cohort.ranges[code] = r;
  _cohortOffset = 0;
  runCohort();
}

function toggleCohort(key, code, on) {
  if (on) _cohort[key].add(code); else _cohort[key].delete(code);
  // A company can't be both required and excluded on the same signal.
  const other = key === 'require' ? 'exclude' : 'require';
  if (on) _cohort[other].delete(code);
  _cohortOffset = 0;  // a new cohort starts on its first page
  runCohort();
  renderCohortBuilder();
}

async function runCohort() {
  const generation = ++_cohortGeneration;
  const offset = _cohortOffset;
  const el = document.getElementById('cohort-result');
  if (!el) return;
  const require = [..._cohort.require], exclude = [..._cohort.exclude];
  const ranges = _cohortRanges();
  if (!require.length && !ranges.length) { el.innerHTML = ''; return; }
  // Remove the prior export button as soon as its criteria become stale.
  el.innerHTML = '<p class="muted">Loading cohort…</p>';

  const data = await api('/api/cohort', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({require: require, exclude: exclude, ranges: ranges,
                          offset: offset, limit: COHORT_PAGE}),
  });
  if (generation !== _cohortGeneration) return;
  if (!data || data.error) {
    el.innerHTML = data ? '<div class="test-result error">' + escHtml(data.error) + '</div>' : '';
    return;
  }

  let html = '<div style="border-top:1px solid var(--border);margin-top:20px;padding-top:20px">' +
    '<div class="cohort-size">' + data.size + '</div>' +
    '<div class="muted" style="font-size:13px;margin-top:2px">compan' +
      (data.size === 1 ? 'y matches' : 'ies match') + ' this cohort right now</div>';

  if (data.companies && data.companies.length) {
    html += '<div class="table-card" style="margin-top:16px"><table><thead><tr>' +
      '<th>Company</th><th>Domain</th><th>Industry</th><th>Location</th>' +
      '</tr></thead><tbody>' +
      data.companies.map(c =>
        '<tr><td>' + escHtml(c.name) + '</td><td class="muted">' + escHtml(c.domain) + '</td>' +
        '<td class="muted">' + escHtml(c.industry) + '</td>' +
        '<td class="muted">' + escHtml(c.location) + '</td></tr>'
      ).join('') + '</tbody></table></div>';

    const first = data.offset + 1, last = data.offset + data.companies.length;
    const hasPrev = data.offset > 0, hasNext = last < data.size;
    html += '<div style="display:flex;align-items:center;gap:8px;margin-top:10px">' +
      '<span class="muted" style="font-size:12px">Showing ' + first + '&ndash;' + last +
        ' of ' + data.size + '</span>' +
      '<span style="flex:1"></span>' +
      '<button class="btn btn-secondary btn-sm" onclick="pageCohort(-1)"' +
        (hasPrev ? '' : ' disabled') + '>Prev</button>' +
      '<button class="btn btn-secondary btn-sm" onclick="pageCohort(1)"' +
        (hasNext ? '' : ' disabled') + '>Next</button>' +
      '<button class="btn btn-secondary btn-sm" onclick="exportCohort(this)">Export CSV</button>' +
      '</div>';
  } else if (data.size === 0) {
    html += '<p class="muted" style="font-size:13px;margin-top:12px">' +
      'No company carries all of those yet. Either loosen the cohort, or run ' +
      'prospecting to collect more.</p>';
  } else if (_cohortOffset > 0) {
    // The cohort shrank under us (a re-profile, a delete): back to page one.
    _cohortOffset = 0;
    return runCohort();
  }
  el.innerHTML = html + '</div>';
}

function _cohortRanges() {
  return Object.entries(_cohort.ranges || {})
    .filter(([, r]) => r.min !== null || r.max !== null)
    .map(([code, r]) => ({code: code, min: r.min, max: r.max}));
}

async function exportCohort(button) {
  const qs = new URLSearchParams({require: [..._cohort.require].join(','),
                                  exclude: [..._cohort.exclude].join(',')});
  // Ranges travel as "CODE:min:max", a blank side meaning no limit.
  const ranges = Object.entries(_cohort.ranges || {})
    .map(([code, r]) => code + ':' + (r.min ?? '') + ':' + (r.max ?? ''));
  if (ranges.length) qs.set('ranges', ranges.join(','));
  button.disabled = true;
  button.textContent = 'Exporting…';
  let url;
  let link;
  try {
    const response = await authFetch('/api/cohort.csv?' + qs);
    if (await lockIfRefused(response)) throw new Error('Dashboard authorization required');
    if (!response.ok) throw new Error('Export failed (HTTP ' + response.status + ')');
    url = URL.createObjectURL(await response.blob());
    link = document.createElement('a');
    link.href = url;
    link.download = 'cohort.csv';
    document.body.appendChild(link);
    link.click();
    button.textContent = 'Export CSV';
  } catch (error) {
    button.textContent = 'Export failed — retry';
  } finally {
    if (link) link.remove();
    // Give the browser time to start consuming the download before revoking.
    if (url) setTimeout(() => URL.revokeObjectURL(url), 1000);
    button.disabled = false;
  }
}

function pageCohort(dir) {
  _cohortOffset = Math.max(0, _cohortOffset + dir * COHORT_PAGE);
  runCohort();
}

// ── Settings ──

async function loadSettings() {
  const data = await api('/api/settings');
  if (!data) return;

  // Active provider indicator
  const prov = data.provider || 'instantly';
  const provEl = document.getElementById('active-provider');
  if (provEl) provEl.textContent = prov;

  // Secret fields never echo a value — show a "saved" placeholder instead.
  const savedPh = (id, isSet, base) => {
    const el = document.getElementById(id);
    if (!el) return;
    el.value = '';
    el.placeholder = isSet ? 'Uloženo — vložte novou hodnotu pro změnu' : base;
  };
  const tag = (id, ok, okLabel) => {
    const el = document.getElementById(id);
    if (!el) return;
    el.className = 'email-tag ' + (ok ? 'verified' : 'guess');
    el.textContent = ok ? okLabel : 'nenastaveno';
  };

  // Non-secret values repopulate
  document.getElementById('gmail-id').value = data.gmail_client_id || '';
  document.getElementById('smtp-host').value = data.smtp_host || '';
  document.getElementById('smtp-port').value = data.smtp_port || '';
  document.getElementById('smtp-user').value = data.smtp_username || '';
  document.getElementById('imap-host').value = data.imap_host || '';
  document.getElementById('imap-port').value = data.imap_port || '';
  document.getElementById('imap-user').value = data.imap_username || '';
  document.getElementById('m365-client').value = data.m365_client_id || '';
  document.getElementById('m365-tenant').value = data.m365_tenant_id || '';
  document.getElementById('linkedin-email').value = data.linkedin_email || '';
  document.getElementById('cf-account-id').value = data.cloudflare_account_id || '';

  savedPh('gmail-secret', data.gmail_client_secret_set, 'Enter client secret');
  savedPh('smtp-pass', data.smtp_password_set, 'Enter password / app password');
  savedPh('imap-pass', data.imap_password_set, 'Same as SMTP password');
  document.getElementById('imap-same-pass').checked = !data.imap_password_set;
  savedPh('instantly-key', data.instantly_api_key_set, 'Enter your Instantly API key');
  savedPh('reoon-key', data.reoon_api_key_set, '600 free/mo — firma66.com/email-verifier');
  savedPh('zerobounce-key', data.zerobounce_api_key_set, '100 free/mo — best for M365/Workspace catch-alls');
  savedPh('hunter-key', data.hunter_api_key_set, '50 free/mo + email-pattern lookup');
  savedPh('linkedin-password', data.linkedin_password_set, 'Enter password');
  savedPh('cf-api-token', data.cloudflare_api_token_set, 'Your Cloudflare API Token');

  // Gmail auth status chip
  const g = document.getElementById('gmail-status');
  if (g) {
    const realId = /^\d+-[0-9a-z]+\.apps\.googleusercontent\.com$/.test((data.gmail_client_id || '').trim());
    if (data.gmail_client_id && !realId) { g.className = 'email-tag invalid'; g.textContent = 'client ID nevypadá správně'; }
    else if (data.gmail_authorized) { g.className = 'email-tag verified'; g.textContent = 'ověřeno'; }
    else if (data.gmail_client_secret_set) { g.className = 'email-tag risky'; g.textContent = 'přihlaste se u schránek'; }
    else { g.className = 'email-tag guess'; g.textContent = 'nenastaveno'; }
  }
  const m = document.getElementById('m365-status');
  if (m) {
    const realM = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test((data.m365_client_id || '').trim());
    if (data.m365_client_id && !realM) { m.className = 'email-tag invalid'; m.textContent = 'client ID nevypadá správně'; }
    else if (data.m365_authorized) { m.className = 'email-tag verified'; m.textContent = 'ověřeno'; }
    else if (data.m365_client_id) { m.className = 'email-tag risky'; m.textContent = 'přihlaste se u schránek'; }
    else { m.className = 'email-tag guess'; m.textContent = 'nenastaveno'; }
  }
  tag('reoon-status', data.reoon_api_key_set, 'nastaveno');
  tag('zerobounce-status', data.zerobounce_api_key_set, 'nastaveno');
  tag('hunter-status', data.hunter_api_key_set, 'nastaveno');
}

function saveGmail() {
  const payload = {GMAIL_CLIENT_ID: document.getElementById('gmail-id').value.trim()};
  const sec = document.getElementById('gmail-secret').value;
  if (sec) payload.GMAIL_CLIENT_SECRET = sec;
  saveEnv(payload, 'Uloženo. Teď se přihlaste v seznamu schránek.').then(loadSettings);
}

function saveSmtp() {
  const payload = {
    SMTP_HOST: document.getElementById('smtp-host').value.trim(),
    SMTP_PORT: document.getElementById('smtp-port').value.trim(),
    SMTP_USERNAME: document.getElementById('smtp-user').value.trim(),
  };
  const pass = document.getElementById('smtp-pass').value;
  if (pass) payload.SMTP_PASSWORD = pass;
  // Blank IMAP fields fall back to the SMTP ones. A typed IMAP password wins;
  // otherwise the checkbox clears it back to the SMTP one, and an unticked
  // empty box keeps whatever IMAP password is saved.
  payload.IMAP_HOST = document.getElementById('imap-host').value.trim();
  payload.IMAP_PORT = document.getElementById('imap-port').value.trim();
  payload.IMAP_USERNAME = document.getElementById('imap-user').value.trim();
  const imapPass = document.getElementById('imap-pass').value;
  if (imapPass) payload.IMAP_PASSWORD = imapPass;
  else if (document.getElementById('imap-same-pass').checked) payload.IMAP_PASSWORD = '';
  saveEnv(payload, 'Nastavení SMTP je uložené.').then(loadSettings);
}

function saveMicrosoft() {
  const client = document.getElementById('m365-client').value.trim();
  if (!client) { showToast('Nejdřív vložte Application (client) ID.', 'error'); return; }
  saveEnv({M365_CLIENT_ID: client, M365_TENANT_ID: document.getElementById('m365-tenant').value.trim()},
          'Uloženo. Teď se přihlaste v seznamu schránek.').then(loadSettings);
}

function saveVerifiers() {
  const payload = {};
  const r = document.getElementById('reoon-key').value;
  const z = document.getElementById('zerobounce-key').value;
  const h = document.getElementById('hunter-key').value;
  if (r) payload.REOON_API_KEY = r;
  if (z) payload.ZEROBOUNCE_API_KEY = z;
  if (h) payload.HUNTER_API_KEY = h;
  if (!Object.keys(payload).length) { showToast('Vložte alespoň jeden klíč.', 'error'); return; }
  saveEnv(payload, 'Ověřovací klíče jsou uložené.').then(loadSettings);
}

async function saveEnv(payload, okMsg) {
  const data = await api('/api/settings/env', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(payload)
  });
  if (data && data.success) showToast(okMsg, 'success');
  else showToast((data && data.message) || 'Uložení se nepodařilo. Běží dashboard?', 'error');
}

// Secrets are only sent when typed: an empty box means "keep the saved one".
function saveInstantly() {
  const key = document.getElementById('instantly-key').value.trim();
  if (!key) { showToast('Vložte nový klíč. Uložený zůstává beze změny.', 'error'); return; }
  saveEnv({INSTANTLY_API_KEY: key}, 'API klíč Instantly je uložený.');
}

function saveLinkedIn() {
  const payload = {LINKEDIN_EMAIL: document.getElementById('linkedin-email').value.trim()};
  const pass = document.getElementById('linkedin-password').value;
  if (pass) payload.LINKEDIN_PASSWORD = pass;
  saveEnv(payload, 'Přihlášení na LinkedIn je uložené.');
}

function saveCloudflare() {
  const payload = {CLOUDFLARE_ACCOUNT_ID: document.getElementById('cf-account-id').value.trim()};
  const token = document.getElementById('cf-api-token').value.trim();
  if (token) payload.CLOUDFLARE_API_TOKEN = token;
  saveEnv(payload, 'Přihlášení na Cloudflare je uložené.');
}

async function testInstantly() {
  const key = document.getElementById('instantly-key').value.trim();
  const el = document.getElementById('instantly-test-result');
  el.innerHTML = '<div class="test-result pending">Testuji&hellip;</div>';
  const data = await api('/api/settings/test-instantly', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({api_key: key})
  });
  if (!data) {
    el.innerHTML = '<div class="test-result error">Na server dashboardu se nepodařilo připojit.</div>';
    return;
  }
  el.innerHTML = '<div class="test-result ' + (data.success ? 'success' : 'error') + '">' + escHtml(failMsg(data, '')) + '</div>';
}

// ── R Flow system overview ──

function systemStateName(state) {
  return ({
    active: 'Active',
    inactive: 'Inactive',
    error: 'Error',
    not_configured: 'Not configured',
  })[state] || 'Error';
}

function systemStatusCard(label, item, detail) {
  item = item || {};
  const state = item.state || 'error';
  return '<div class="acq-status-card">' +
    '<span class="muted">' + escHtml(label) + '</span>' +
    '<strong class="system-state system-' + escHtml(state) + '">' +
      systemStateName(state) + '</strong>' +
    (detail ? '<span class="muted">' + escHtml(detail) + '</span>' : '') +
  '</div>';
}

async function loadSystemStatus() {
  const data = await api('/api/system/status');
  const headerDot = document.getElementById('header-dot');
  const headerText = document.getElementById('header-status-text');

  if (_locked) return;  // the header already says "Locked"
  if (!data) {
    headerDot.className = 'status-dot offline';
    headerText.textContent = 'Offline';
    return;
  }
  const backend = data.backend || {};
  headerDot.className = 'status-dot ' +
    (backend.state === 'active' ? 'running' : backend.state === 'error' ? 'offline' : 'stopped');
  headerText.textContent = 'R Flow ' + systemStateName(backend.state).toLowerCase();

  const pause = data.pause_all || {};
  const sending = data.sending || {};
  const autonomy = data.reply_autonomy || {};
  const outbox = data.outbox || {};
  const container = document.getElementById('system-status-grid');
  container.innerHTML =
    systemStatusCard('Backend', backend, backend.detail) +
    systemStatusCard('Local dashboard', data.dashboard, data.dashboard?.detail) +
    systemStatusCard('SQLite database', data.database, data.database?.detail) +
    systemStatusCard('Inbox synchronization', data.inbox_sync,
      data.inbox_sync?.last_result
        ? 'Last sync: ' + data.inbox_sync.last_result +
          (data.inbox_sync.last_completed_at ? ' · ' + formatDate(data.inbox_sync.last_completed_at) : '')
        : data.inbox_sync?.detail) +
    systemStatusCard('Claude orchestration', data.claude, data.claude?.detail) +
    systemStatusCard('Reply autonomy', autonomy,
      'Mode: ' + (autonomy.mode || 'unknown').replace(/_/g, ' ').toUpperCase()) +
    systemStatusCard('Pause All', pause,
      pause.paused === true ? 'All operator-controlled automations are paused.' :
        pause.paused === false ? 'Not paused.' : 'State unavailable.') +
    systemStatusCard('Sending kill switch', sending, sending.paused
      ? 'Paused' + (sending.reason ? ': ' + sending.reason : '') : 'Not paused.') +
    systemStatusCard('Outbox', outbox,
      (outbox.pending_review || 0) + ' awaiting review · ' +
      (outbox.approved || 0) + ' approved · ' + (outbox.sending || 0) + ' sending');

  const events = data.recent_events || [];
  document.getElementById('system-events').innerHTML = events.length
    ? events.map(event =>
        '<div class="tl-row"><span class="tl-icon">' + icon('activity') + '</span>' +
        '<span class="tl-text">' + escHtml(event.action || 'event') + '</span>' +
        '<span class="tl-agent">' + escHtml(event.source || '') +
        (event.at ? ' · ' + escHtml(formatDate(event.at)) : '') + '</span></div>'
      ).join('')
    : '<p class="muted">No system events recorded yet.</p>';
}

// ── Pipeline data ──

// Calls today per subscription — each labelled with the provider it ran on.
function brainCallChips(data) {
  const chip = (label, n) => '<span class="chip">' + label + ' calls today <b>' + escHtml(String(n || 0)) + '</b></span>';
  const codex = data.codex_calls_today || 0;
  const st = data.brain_status || {};
  // A paused brain must not look healthy: say so, and why.
  const paused = st.status === 'paused'
    ? '<span class="chip" title="' + escHtml(st.reason || '') + '">' +
      escHtml(st.provider === 'codex' ? 'Codex' : 'Brain') + ' <b>paused</b>: ' +
      escHtml((st.reason || '').slice(0, 120)) + '</span>'
    : '';
  if (data.brain_provider === 'codex') {
    return paused + chip('Codex', codex) + (data.claude_calls_today ? chip('Claude', data.claude_calls_today) : '');
  }
  return paused + chip('Claude', data.claude_calls_today) + (codex ? chip('Codex', codex) : '');
}

function fmtTokens(n) {
  n = n || 0;
  if (n >= 1e9) return (n / 1e9).toFixed(1) + 'B';
  if (n >= 1e6) return (n / 1e6).toFixed(1) + 'M';
  if (n >= 1e3) return (n / 1e3).toFixed(1) + 'k';
  return String(n);
}


function emailTag(p) {
  if (!p.email) return '';
  // Fall back to the legacy boolean for rows predating email_status.
  const status = p.email_status || (p.email_verified ? 'verified' : 'guess');
  if (!own(STATUS, status)) return '';
  const m = statusMeta(status);
  return ' <span class="mini t-' + m.tone + '" title="Email ' + escHtml(m.label.toLowerCase()) + '">' +
    escHtml(m.label) + '</span>';
}

// Quota gauges for the ACTIVE provider only: Claude's are the numbers
// `/usage` shows in Claude Code; Codex's are the ChatGPT plan's limits.
// When they can't be read, say so rather than hiding the card.
function quotaCardHtml(data) {
  const provider = data && data.quota_provider;
  if (!provider) return '';
  const title = provider === 'codex' ? 'Codex (ChatGPT plan) Quota' : 'Claude Subscription Quota';
  let html = '<h2>' + escHtml(title) + '</h2>';
  if (!data.quota || !Object.keys(data.quota).length) {
    const why = provider === 'codex'
      ? "Quota unavailable: rFlow couldn't read your ChatGPT plan's limits (check codex login, the Codex CLI version, and network)."
      : "Quota unavailable: rFlow couldn't read your Claude subscription's limits (check claude login and network).";
    return html + '<p class="muted">' + escHtml(why) + ' Until it can, budgets count rFlow\'s own calls.</p>';
  }
  const labels = {five_hour: '5-hour window', seven_day: 'Weekly', primary: 'Primary window',
                  secondary: 'Secondary window', limit_reached: 'Usage limit reached'};
  for (const [key, w] of Object.entries(data.quota)) {
    const pct = Math.min(100, Math.max(0, w.utilization || 0));
    const color = pct >= 80 ? 'yellow' : 'green';
    const resets = w.resets_at ? 'resets ' + formatDate(w.resets_at) : '';
    html += '<div class="progress-wrap">' +
      '<div class="progress-label">' +
        '<span class="text">' + escHtml(labels[key] || key) + (resets ? ' &middot; ' + escHtml(resets) : '') + '</span>' +
        '<span class="pct">' + pct.toFixed(0) + '%</span>' +
      '</div>' +
      '<div class="progress-bar"><div class="progress-fill ' + color + '" style="width:' + pct + '%"></div></div>' +
    '</div>';
  }
  return html;
}

async function loadUsage() {
  const data = await api('/api/usage');
  const statsEl = document.getElementById('usage-stats');
  if (!data) { statsEl.innerHTML = offlineState(); return; }

  const quotaEl = document.getElementById('usage-quota');
  const qHtml = quotaCardHtml(data);
  quotaEl.innerHTML = qHtml;
  quotaEl.style.display = qHtml ? 'block' : 'none';

  // Totals cards — usage-first (calls is the headline; tokens as chips).
  // No dollars: on a subscription plan usage isn't billed per token.
  const t = data.totals || {};
  const card = (label, p) => {
    p = p || {};
    return '<div class="stat-card"><div class="label">' + label + '</div>' +
      '<div class="value">' + (p.calls || 0) + '</div>' +
      '<div class="breakdown">' +
        '<span class="chip">calls</span>' +
        '<span class="chip">out <b>' + fmtTokens(p.output_tokens) + '</b></span>' +
        '<span class="chip">in <b>' + fmtTokens(p.input_tokens) + '</b></span>' +
        '<span class="chip">cached <b>' + fmtTokens(p.cache_read_tokens) + '</b></span>' +
      '</div></div>';
  };
  statsEl.innerHTML = card('Today', t.today) + card('Last 7 Days', t.week) + card('Last 30 Days', t.month);

  // Daily columns — output tokens per day (the work done)
  const dailyEl = document.getElementById('usage-daily');
  const days = (data.by_day || []).slice(-30);
  if (days.length) {
    const maxOut = Math.max(...days.map(d => d.output_tokens || 0), 1);
    dailyEl.innerHTML = '<h2>Output tokens per day <span class="hint muted" style="font-weight:400">last ' +
      days.length + ' days · peak ' + fmtTokens(maxOut) + '</span></h2>' +
      '<div class="chart-cols" role="img" aria-label="Output tokens per day">' + days.map(d =>
        '<span class="col" title="' + escHtml(d.day || '') + ': ' + fmtTokens(d.output_tokens) + ' out, ' +
          (d.calls || 0) + ' calls"><i style="height:' + Math.max(2, (d.output_tokens || 0) / maxOut * 100) + '%"></i></span>'
      ).join('') + '</div>' +
      '<div class="chart-axis"><span>' + escHtml(days[0].day || '') + '</span><span>' +
        escHtml(days[days.length - 1].day || '') + '</span></div>';
    dailyEl.style.display = 'block';
  } else {
    dailyEl.style.display = 'none';
  }

  // Breakdown tables — calls + tokens, no cost column
  const tablesEl = document.getElementById('usage-tables');
  const table = (title, rows, keyName) => {
    if (!rows || !rows.length) return '';
    const max = Math.max(...rows.map(r => r.calls || 0), 1);
    let h = '<div class="card flush"><div class="card-head"><h3>' + title + '</h3></div><table><thead><tr>' +
      '<th>' + keyName + '</th><th>Calls</th><th class="num">Input</th><th class="num">Output</th><th class="num">Cache read</th>' +
      '</tr></thead><tbody>';
    for (const r of rows) {
      h += '<tr><td class="cell-main">' + escHtml(String(r[keyName.toLowerCase()] || '')) + '</td>' +
        '<td><span class="meter-row"><span class="bar" style="width:120px"><span style="width:' +
          (100 * (r.calls || 0) / max) + '%;background:var(--accent)"></span></span><span class="v">' + (r.calls || 0) + '</span></span></td>' +
        '<td class="num muted">' + fmtTokens(r.input_tokens) + '</td>' +
        '<td class="num">' + fmtTokens(r.output_tokens) + '</td>' +
        '<td class="num muted">' + fmtTokens(r.cache_read_tokens) + '</td></tr>';
    }
    return h + '</tbody></table></div>';
  };

  const anyRows = (data.by_agent || []).length || (data.by_task || []).length;
  if (!anyRows) {
    tablesEl.innerHTML = emptyState(icon('usage'), 'No usage recorded yet',
      'Once rFlow starts making model calls (Claude or Codex), every one is logged here with exact calls and tokens by provider, agent and task.');
  } else {
    const providers = data.by_provider || [];
    const showProviders = providers.length > 1 || (providers.length === 1 && providers[0].provider !== 'claude');
    tablesEl.innerHTML =
      (showProviders ? table('By Provider (30 days)', providers, 'Provider') : '') +
      table('By Agent (30 days)', data.by_agent, 'Agent') +
      table('By Task (30 days)', data.by_task, 'Task') +
      table('By Model (30 days)', data.by_model, 'Model');
  }
}

// ── Outbox: a decisions desk, not a wall of drafts ──
//
// Approving mail is a queue of one-at-a-time judgements. Showing all of them
// stacked invites a single "approve all" reflex, which is exactly the review
// the approval ladder exists to prevent. One email fills the pane; the rest
// wait in the rail.

async function loadOutbox() {
  const [data, mode] = await Promise.all([api('/api/outbox'), api('/api/sending-mode')]);
  _sendingMode = mode && !mode.error ? mode : null;
  const banner = document.getElementById('outbox-banner');
  const desk = document.getElementById('outbox-desk');
  const list = document.getElementById('outbox-list');
  const actions = document.getElementById('outbox-actions');
  if (!data) { desk.innerHTML = offlineState(); list.innerHTML = ''; return; }
  if (data.error) {
    // Never let a failed read pass for "Nothing to review".
    desk.innerHTML = emptyState(icon('alert'), 'Couldn\'t read the Outbox', escHtml(data.error));
    list.innerHTML = '';
    return;
  }

  const pending = data.pending || [];
  _desk.items = pending;
  _desk.footer = data.footer || '';
  // Keep the desk on the draft being edited even if the list shifted.
  const editingAt = _desk.editing ? pending.findIndex(p => p.id === _desk.editing) : -1;
  if (editingAt >= 0) _desk.i = editingAt;
  else if (_desk.editing) {
    _desk.editing = null;
    _desk.unsaved = null;
  }
  if (_desk.i >= pending.length) _desk.i = Math.max(0, pending.length - 1);
  navCount('nav-outbox', pending.length);

  actions.innerHTML =
    (pending.length && !data.paused
      ? (pending.some(p => !heldReason(p) &&
          !p.context?.authorization?.approval_problem)
        ? '<button class="btn btn-primary btn-sm" onclick="outboxApproveAll()" ' +
          'title="Only recipient-authorized drafts are approved; held drafts are left for individual review">Approve eligible all</button>' : '') : '') +
    (data.paused
      ? '<button class="btn btn-secondary btn-sm" onclick="sendingToggle(\'resume\')">' +
        'Resume sending</button>'
      : '<button class="btn btn-secondary btn-sm" onclick="sendingToggle(\'pause\')">' +
        'Pause all sending</button>');

  // The kill switch gets a banner only when it's actually on — a permanent
  // bar for a thing that isn't happening is just noise.
  banner.innerHTML = sendingModeBanner(_sendingMode) +
    (data.authorization_review_problem
      ? '<div class="banner bad">' + icon('alert') + '<div><b>Recipient authorization cannot be checked</b>' +
        '<p>' + escHtml(data.authorization_review_problem) + '</p></div></div>' : '') +
    (data.paused
    ? '<div class="banner bad">' + icon('alert') + '<div><b>Sending is paused</b>' +
        '<p>' + escHtml(data.paused) + '. Approved mail stays queued until you resume.</p></div></div>'
    : '');
  // Only once there is mail to warn about: a fresh install sends nothing.
  const anyMail = pending.length || (data.approved || []).length || (data.sent || []).length;
  if (data.compliance_notice && anyMail) {
    banner.innerHTML +=
      '<div class="banner wait">' + icon('alert') + '<div><b>Add your postal address</b>' +
        '<p>' + escHtml(data.compliance_notice) + '</p></div></div>';
  }

  desk.innerHTML = pending.length ? renderDesk(pending, _desk.i) :
    '<div class="card">' + emptyState(icon('check'), 'Nothing to review',
      _sendingMode && _sendingMode.mode === 'autopilot'
        ? 'Autopilot is on, so rFlow sends on its own. Anything it holds for you shows up here.'
        : 'Every draft rFlow writes lands here first. Approve one and it sends on schedule.') +
    '</div>';

  const table = (title, rows, cols) => {
    if (!rows || !rows.length) return '';
    let h = '<div class="subhead">' + title + ' <span class="hint">' + rows.length + '</span></div>' +
      '<div class="table-card"><table class="nowrap clip"><thead><tr>' +
      cols.map(c => '<th>' + c[0] + '</th>').join('') + '</tr></thead><tbody>';
    for (const r of rows) {
      h += '<tr>' + cols.map(c => '<td' + (c[2] ? ' class="muted"' : '') + '>' +
        (c[3] ? c[1](r) : escHtml(String(c[1](r) ?? ''))) + '</td>').join('') + '</tr>';
    }
    return h + '</tbody></table></div>';
  };

  const uncertain = (data.failed || []).filter(r => r.status === 'unknown_delivery');
  const uncertaintyTable = uncertain.length
    ? '<div class="subhead">Delivery needs checking <span class="hint">' +
      uncertain.length + '</span></div><div class="table-card"><table class="nowrap clip">' +
      '<thead><tr><th>To</th><th>Subject</th><th>Reason</th><th>Decision</th></tr></thead><tbody>' +
      uncertain.map(r => '<tr><td>' + escHtml(r.to_email) + '</td><td>' +
        escHtml(r.subject) + '</td><td class="muted">' + escHtml(r.error) + '</td><td>' +
        '<button class="btn btn-secondary btn-sm" onclick="reconcileOutboxDelivery(' +
        jsq(r.id) + ',\'sent\')">Confirm sent</button> ' +
        '<button class="btn btn-secondary btn-sm" onclick="reconcileOutboxDelivery(' +
        jsq(r.id) + ',\'not_sent\')">Confirm not sent</button></td></tr>').join('') +
      '</tbody></table><p class="hint">Check the sending mailbox first. A not-sent decision returns the draft for fresh approval; it does not send it.</p></div>'
    : '';
  list.innerHTML =
    uncertaintyTable +
    table('Approved &amp; scheduled', data.approved, [
      ['To', r => r.to_email], ['Step', r => r.step], ['Subject', r => r.subject],
      ['Sends', r => r.status === 'sending' ? badge(r.status) : escHtml(formatDate(r.send_at)), true, true],
    ]) +
    table('Recently sent', data.sent, [
      ['To', r => r.to_email], ['Step', r => r.step], ['Subject', r => r.subject],
      ['Sent', r => formatDate(r.sent_at), true],
    ]) +
    table('Didn\'t send', (data.failed || []).filter(r => r.status !== 'unknown_delivery'), [
      ['To', r => r.to_email], ['Status', r => badge(r.status), false, true],
      ['Reason', r => r.error, true], ['Updated', r => formatDate(r.updated_at), true],
    ]);
}

async function reconcileOutboxDelivery(itemId, outcome) {
  const warning = outcome === 'sent'
    ? 'Confirm only after checking the provider Sent folder and matching this message. Enter the provider message ID:'
    : 'Confirm only after checking the provider Sent folder and verifying it was not sent. Add what you checked:';
  const evidence = (window.prompt(warning) || '').trim();
  if (!evidence) return;
  const payload = {outcome, evidence};
  if (outcome === 'sent') {
    payload.provider_message_id = (window.prompt('Provider message ID:') || '').trim();
    payload.sent_at = (window.prompt(
      'Provider send timestamp (ISO 8601 with timezone):', new Date().toISOString(),
    ) || '').trim();
    if (!payload.provider_message_id || !payload.sent_at) return;
  }
  const result = await api('/api/outbox/' + encodeURIComponent(itemId) + '/reconcile-delivery', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(payload),
  });
  if (result && result.success) {
    showToast(outcome === 'sent'
      ? 'Recorded as sent; the follow-up ledger will reconcile on its next cycle.'
      : 'Recorded as not sent. The draft must be reviewed and approved again.', 'success');
    await loadOutbox();
  } else {
    showToast(failMsg(result, 'Could not reconcile delivery.'), 'error');
  }
}

const CONTACT_SOURCES = {
  known_company_backfill: 'team page on their site',
  company_website: 'team page on their site',
  scraped_mailto: 'address published on their site',
  linkedin_search: 'LinkedIn search',
  hunter_domain_search: 'Hunter domain search',
  job_board: 'job board',
  web_search: 'web search',
};

// What the draft is built on, so every claim can be checked against it.
function renderDeskContext(ctx, itemId) {
  if (!ctx) return '';
  const row = (k, v) => v ? '<div class="k">' + k + '</div><div class="v">' + v + '</div>' : '';
  const href = safeHref(ctx.website);
  const site = href
    ? '<a href="' + href + '" target="_blank" rel="noopener noreferrer">' +
        escHtml(ctx.website.replace(/^https?:\/\//i, '')) + ' &#8599;</a>'
    : '';
  const who = [ctx.contact, ctx.contact_title].filter(Boolean).map(escHtml).join(' &middot; ');
  const email = [ctx.email_status, ctx.score ? 'score ' + ctx.score : '']
    .filter(Boolean).map(escHtml).join(' &middot; ');
  const signals = Object.entries(ctx.signals || {})
    .map(([k, v]) => escHtml(k) + ': <b>' + escHtml(v) + '</b>').join('<br>');
  return '<div class="desk-context">' +
    row('Company', escHtml(ctx.company)) +
    row('Website', site) +
    row('About', escHtml(ctx.description)) +
    row('Contact', who) +
    row('Found via', escHtml(Object.prototype.hasOwnProperty.call(CONTACT_SOURCES, ctx.contact_source)
      ? CONTACT_SOURCES[ctx.contact_source] : ctx.contact_source)) +
    row('Email', email) +
    row('Permission to contact', renderAuthorizationReview(ctx.authorization, itemId)) +
    row('Signals', signals) +
    row('Campaign', ctx.campaign ? escHtml(ctx.campaign) +
      ' <span class="muted">(how they were found, not a fact about them)</span>' : '') +
    row('Writer notes', escHtml(ctx.notes)) +
  '</div>';
}

function renderAuthorizationReview(auth, itemId) {
  if (!auth) {
    return '<span class="badge t-bad">BLOCKED</span> Authorization status is unavailable.';
  }
  const verified = auth.status === 'verified';
  const details = [
    ['Contact source', auth.contact_source],
    ['Contact type', auth.contact_type],
    ['Sender legal name', auth.sender_legal_name],
    ['Legal basis', auth.basis],
    ['Basis reason', auth.basis_reason],
    ['Purpose', auth.purpose],
    ['Evidence reference', auth.evidence_ref],
    ['Verified by', auth.reviewed_by],
    ['Verified at', auth.verified_at],
    ['Granted at', auth.granted_at],
    ['Expires at', auth.expires_at],
    ['Objection / suppression', auth.objection],
  ].filter(([, value]) => value)
    .map(([label, value]) => '<div><b>' + label + ':</b> ' + escHtml(value) + '</div>')
    .join('');
  const checks = [
    ['Prior informed consent documented', auth.prior_informed_consent],
    ['GDPR basis documented', auth.gdpr_basis_documented],
    ['Transparency documented', auth.transparency_documented],
    ['Obtained during sale', auth.obtained_during_sale],
    ['Own similar service', auth.own_similar_service],
    ['Opt-out offered at collection', auth.opt_out_at_collection],
  ].map(([label, value]) => '<div><b>' + label + ':</b> ' +
      (value ? 'Yes' : 'No') + '</div>').join('');
  const problems = (auth.problems || [])
    .map(problem => '<div>' + escHtml(problem) + '</div>').join('');
  const discovery = !auth.contact_source && auth.discovery_source
    ? '<div>Public discovery source (not proof of permission): ' +
      escHtml(auth.discovery_source) + '</div>' : '';
  const approvalProblem = auth.approval_problem
    ? '<div class="text-bad"><b>Approval blocked:</b> ' +
      escHtml(auth.approval_problem) + '</div>' : '';
  const doNotContact = auth.objection || (auth.problems || []).some(problem =>
    String(problem).toLowerCase().includes('do-not-contact'));
  const form = auth.can_record && !verified && !auth.objection && !doNotContact
    ? '<form class="authorization-form" onsubmit="saveOutboxAuthorization(event,' +
      jsq(itemId) + ');return false">' +
      '<h4>Record recipient-specific evidence</h4>' +
      '<p class="muted">Enter facts from the actual record. Do not infer consent or a legal basis. ' +
      'Saving evidence does not approve or send this email.</p>' +
      '<label>Contact source / how the address was obtained<input name="contact_source" required maxlength="500"></label>' +
      '<label>Sender legal name (must match active reviewed configuration)<input name="sender_legal_name" required maxlength="200"></label>' +
      '<label>Purpose (must match the active configured offer)<input name="purpose" required maxlength="500"></label>' +
      '<label>Legal basis<select name="basis" required><option value="">Select documented basis</option>' +
      '<option value="prior_consent">Prior informed consent</option>' +
      '<option value="existing_customer">Existing customer exception</option></select></label>' +
      '<label>Contact type<select name="contact_type" required><option value="">Select recipient type</option>' +
      '<option value="business">Business</option><option value="personal">Personal</option></select></label>' +
      '<label>Reason this basis applies<textarea name="basis_reason" required maxlength="1000"></textarea></label>' +
      '<label>Private evidence reference (not the document contents)<input name="evidence_ref" required maxlength="500"></label>' +
      '<label>Person who reviewed the evidence<input name="reviewed_by" required maxlength="200"></label>' +
      '<label>Permission granted at (your local time)<input type="datetime-local" name="granted_at" required></label>' +
      '<label>Permission expires at (your local time)<input type="datetime-local" name="expires_at" required></label>' +
      '<div class="authorization-checks">' +
      '<label><input type="checkbox" name="prior_informed_consent"> Informed prior consent is documented</label>' +
      '<label><input type="checkbox" name="gdpr_basis_documented"> GDPR basis is documented</label>' +
      '<label><input type="checkbox" name="transparency_documented"> Transparency information is documented</label>' +
      '<label><input type="checkbox" name="obtained_during_sale"> Address obtained during a sale</label>' +
      '<label><input type="checkbox" name="own_similar_service"> Service is the sender’s own similar service</label>' +
      '<label><input type="checkbox" name="opt_out_at_collection"> Opt-out was offered at collection</label>' +
      '</div><button class="btn btn-secondary btn-sm">Save evidence for this recipient</button></form>'
    : '';
  return '<div class="authorization-review">' +
    '<span class="badge ' + (verified ? 't-good">AUTHORIZATION VERIFIED' : 't-bad">SENDING BLOCKED') +
    '</span><div>Approving the draft does not grant permission to contact this recipient.</div>' +
    details + checks + discovery + problems + approvalProblem + form +
    '</div>';
}

function renderClaimValidation(review) {
  if (!review) {
    return '<div class="banner wait"><div><b>Evidence review is unavailable</b>' +
      '<p>This draft will be checked again before it can be sent automatically.</p></div></div>';
  }
  const claims = Array.isArray(review.claims) ? review.claims : [];
  const warning = !['verified', 'qualified'].includes(review.decision);
  const details = claims.map(claim => {
    const sources = (claim.supporting_evidence || []).map(evidence => {
      const href = safeHref(evidence.source_url);
      const source = href
        ? '<a href="' + href + '" target="_blank" rel="noopener noreferrer">' +
          escHtml(evidence.source_title || evidence.source_url) + ' &#8599;</a>'
        : escHtml(evidence.source_title || evidence.source_url || 'Source unavailable');
      return '<div class="muted"><b>' + source + '</b>' +
        (evidence.source_excerpt
          ? '<br>' + escHtml(evidence.source_excerpt) : '') +
        (evidence.last_verified_at
          ? '<br>Verified ' + escHtml(evidence.last_verified_at) : '') +
        '</div>';
    }).join('');
    return '<div class="claim-review-row"><b>' +
      escHtml(claim.validation_result || 'requires_review') + '</b>: ' +
      escHtml(claim.text || '') +
      (sources || '<div class="muted">No supporting source is attached.</div>') +
      '</div>';
  }).join('');
  const status = warning
    ? 'One or more factual claims need operator review.'
    : review.decision === 'qualified'
      ? 'Claims are supported only when phrased as possibilities.'
      : claims.length
        ? 'Claim references are recorded below.'
        : 'No factual company claims were detected.';
  return '<div class="banner ' + (warning ? 'wait' : '') + '">' +
    '<div><b>Evidence review · ' + escHtml(review.decision || 'unknown') + '</b>' +
    '<p>' + escHtml(status) + ' Research version ' +
    escHtml(String(review.research_version || 0)) + '.</p>' +
    (details ? '<div class="claim-review-details">' + details + '</div>' : '') +
    '</div></div>';
}

async function saveOutboxAuthorization(event, itemId) {
  const form = event.target;
  const values = Object.fromEntries(new FormData(form).entries());
  const dateToIso = value => {
    const parsed = new Date(value);
    return Number.isNaN(parsed.getTime()) ? '' : parsed.toISOString();
  };
  for (const key of ['granted_at', 'expires_at']) {
    values[key] = dateToIso(values[key]);
  }
  for (const key of [
    'prior_informed_consent', 'gdpr_basis_documented', 'transparency_documented',
    'obtained_during_sale', 'own_similar_service', 'opt_out_at_collection',
  ]) {
    values[key] = form.elements.namedItem(key).checked;
  }
  const data = await api('/api/outbox/' + encodeURIComponent(itemId) + '/authorization', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(values),
  });
  if (data?.success) {
    showToast(data.message || 'Evidence recorded. Draft remains unapproved.', 'success');
    await loadOutbox();
  } else showToast(failMsg(data, 'Could not record authorization evidence.'), 'error');
}

// ── Sending mode ──
// Automatic mode is opt-in. The backend still applies all independent send
// checks; Manual and Approval Queue both require a human Outbox approval.
let _sendingMode = null, _autopilotArmed = false, _modeBusy = false;

function sendingModeBanner(m) {
  if (!m) return '';
  if (m.mode === 'automatic') {
    return '<div class="banner wait mode-banner">' + icon('alert') + '<div><b>Automatické odesílání je zapnuté</b>' +
      '<p>rFlow odešle e-mail až po kontrolách oprávnění, blokací, doručitelnosti a techniky. ' +
      'Zadržené e-maily čekají na vaši kontrolu' + (m.held ? ' (' + m.held + ' teď)' : '') + '.</p></div>' +
      '<button class="btn btn-secondary btn-sm" onclick="setSendingMode(\'approval_queue\')"' +
        (_modeBusy ? ' disabled' : '') + '>Vypnout automatické odesílání</button></div>';
  }
  return '<div class="banner mode-banner">' + icon('check') + '<div><b>' +
    (m.mode === 'manual' ? 'Ruční režim' : 'Režim schvalovací fronty') + '</b><p>' +
    (m.mode === 'manual'
      ? 'Automatické psaní e-mailů je vypnuté. Spusťte jej sami; každý koncept pak stejně čeká na vaše schválení.'
      : 'rFlow připravuje koncepty na pozadí. Každý e-mail čeká, dokud jej neschválíte.') +
    '</p></div></div>';
}

function sendingModeCard(m) {
  if (!m) return '<div class="card muted">Režim odesílání se nepodařilo načíst.</div>';
  const automatic = m.mode === 'automatic';
  const providerUnsupported = m.provider === 'instantly';
  const domains = (m.your_domains || []).map(escHtml).join(', ') || 'zatím žádná';
  const modeLabel = {manual: 'ruční', approval_queue: 'schvalovací fronta', automatic: 'automatický'}[m.mode] || m.mode;
  let html = '<div class="card mode-card"><h3>Automatické odesílání</h3>' +
    '<p>Nyní: <b>' + escHtml(modeLabel) + '</b>. Každý režim zachovává kontroly blokací, ' +
      'odhlášení, duplicit, zastavení po odpovědi, adres, oprávnění a odesílatele.</p>' +
    '<div class="settings-row"><div><b>Ruční</b><p>Automatické psaní je vypnuté. Spouštíte jej sami a každý e-mail schvalujete.</p></div>' +
      '<button class="btn btn-secondary btn-sm" onclick="setSendingMode(\'manual\')"' +
      (_modeBusy || m.mode === 'manual' ? ' disabled' : '') + '>Použít ruční</button></div>' +
    '<div class="settings-row"><div><b>Schvalovací fronta</b><p>Koncepty se připravují na pozadí a čekají na vaše schválení.</p></div>' +
      '<button class="btn btn-secondary btn-sm" onclick="setSendingMode(\'approval_queue\')"' +
      (_modeBusy || m.mode === 'approval_queue' ? ' disabled' : '') + '>Použít schvalovací frontu</button></div>' +
    '<div class="settings-row"><div><b>Automatický</b><p>Způsobilé e-maily mohou odejít bez jednotlivého schválení, v rámci nastavených limitů a oken.</p></div>' +
      '<button class="btn btn-primary btn-sm" onclick="_autopilotArmed=true;renderSendingModeCard()"' +
      (_modeBusy || automatic || providerUnsupported ? ' disabled' : '') + '>Zapnout automatický…</button></div>' +
    (providerUnsupported ? '<p class="muted">Automatický režim není s Instantly dostupný, protože lokální backend neumí omezit tempo u vzdálených kampaní.</p>' : '') +
    '<p class="muted">Vaše domény: ' + domains + (m.booking_page ? '; rezervační stránka ' + escHtml(m.booking_page) : '') +
      '. Další přidáte v <code>channels.email.link_domains</code> v <code>' + escHtml(m.file) + '</code>.</p>';
  if (_autopilotArmed && !automatic) {
    html += '<div class="convo-actions mode-confirm"><span class="muted">Automatický režim může odeslat způsobilé e-maily bez vaší kontroly. ' +
      'Denní limity, odesílací okna, blokace, oprávnění i technické kontroly zůstávají. Potvrďte napsáním <b>automatic</b>.</span>' +
      '<input class="form-input" id="autopilot-confirm" autocomplete="off" aria-label="Napište automatic pro potvrzení" ' +
        'oninput="document.getElementById(\'autopilot-go\').disabled = this.value.trim().toLowerCase() !== \'automatic\'" ' +
        'onkeydown="if (event.key === \'Enter\' && this.value.trim().toLowerCase() === \'automatic\') setSendingMode(\'automatic\')">' +
      '<button class="btn btn-primary btn-sm" id="autopilot-go" disabled onclick="setSendingMode(\'automatic\')">Potvrdit automatický režim</button>' +
      '<button class="btn btn-ghost btn-sm" onclick="_autopilotArmed=false;renderSendingModeCard()">Zrušit</button></div>';
  }
  return html + '</div>';
}

function renderSendingModeCard() {
  const el = document.getElementById('sending-mode-card');
  if (el) el.innerHTML = sendingModeCard(_sendingMode);
  const input = document.getElementById('autopilot-confirm');
  if (input) input.focus();
}

async function loadSendingModeCard() {
  const m = await api('/api/sending-mode');
  _sendingMode = m && !m.error ? m : null;
  renderSendingModeCard();
}

async function setSendingMode(mode) {
  if (_modeBusy) return;
  const body = {mode};
  if (mode === 'automatic') {
    const input = document.getElementById('autopilot-confirm');
    body.confirm = input ? input.value.trim().toLowerCase() : '';
  }
  _modeBusy = true;
  document.querySelectorAll('.mode-banner button, .mode-card button').forEach(b => { b.disabled = true; });
  try {
    const res = await api('/api/sending-mode', {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body),
    });
    if (res && res.success) {
      _autopilotArmed = false;
      showToast(mode === 'automatic'
        ? 'Automatic sending is on from the next cycle. Ineligible or held emails still wait for you.'
        : 'Automatic sending is off. Every email waits for you' +
          (res.requeued ? '; ' + res.requeued + ' queued automatic messages came back to the Outbox.' : '.') ,
          'success');
    } else {
      showToast(failMsg(res, 'Couldn’t change the sending mode.'), 'error');
    }
  } finally {
    _modeBusy = false;
  }
  loadSendingModeCard();
  loadOutbox();
}

// Why autopilot sent this back for a human (sender: gate.autopilot_review).
const HELD_PREFIX = 'held for your review: ';   // state.HELD_FOR_REVIEW
function heldReason(item) {
  const e = String((item && item.error) || '');
  const why = e.startsWith(HELD_PREFIX) ? e.slice(HELD_PREFIX.length) : '';
  return why.charAt(0).toUpperCase() + why.slice(1);
}

function renderDesk(items, i) {
  const cur = items[i];
  const rail = items.map((it, n) => {
    const who = it.context && it.context.contact ? it.context.contact : it.to_email;
    const parts = String(who || '').split(/[\s@.]+/);
    return '<div class="desk-item ' + (n === i ? 'active' : '') + '" onclick="deskGo(' + n + ')">' +
      '<span class="avatar">' + initials(parts[0], parts[1]) + '</span>' +
      '<div class="di-text"><div class="to">' + escHtml(who) +
        (heldReason(it) ? ' <span class="tag t-bad" title="rFlow held this instead of sending it">Held</span>' : '') +
        '</div>' +
      '<div class="sub">' + escHtml(it.subject || '(no subject)') + '</div></div>' +
    '</div>';
  }).join('');

  const editing = _desk.editing === cur.id;
  const unsaved = (editing && _desk.unsaved) || {subject: cur.subject || '', body: cur.body || ''};
  // A reply keeps its subject: Gmail threads by it.
  const fixedSubject = cur.kind === 'reply'
    ? ' readonly title="A reply keeps its subject so it stays in the thread"' : '';
  const draft = editing
    ? '<input id="desk-subject" class="desk-edit-subject" value="' + escHtml(unsaved.subject) + '"' +
        fixedSubject + ' oninput="deskKeep()">' +
      '<textarea id="desk-body" class="desk-edit-body" rows="14" oninput="deskKeep()">' +
        escHtml(unsaved.body) + '</textarea>'
    : '<div class="subject">' + escHtml(cur.subject || '(no subject)') + '</div>' +
      '<div class="body">' + escHtml(cur.body) + '</div>';
  // Cold email leaves with the footer underneath; show it as it will go out.
  // Not added again when the body already ends with it, as in the Sender.
  const added = cur.kind === 'sequence' && !(cur.body || '').trimEnd().endsWith(_desk.footer)
    ? _desk.footer : '';
  const footer = added
    ? '<div class="desk-footer" title="Added when it sends (compliance in rflow.yaml)">' +
        escHtml(added) + '</div>' : '';
  const actions = editing
    ? '<button class="btn btn-primary" onclick="deskSave(' + jsq(cur.id) + ')">Save</button>' +
      '<button class="btn btn-secondary" onclick="deskEdit(null)">Cancel</button>'
    : (cur.context?.authorization?.approval_problem
        ? '<button class="btn btn-primary" disabled title="' +
          escHtml(cur.context.authorization.approval_problem) + '">Approval blocked</button>'
        : '<button class="btn btn-primary" onclick="outboxAct(' + jsq(cur.id) + ',\'approve\')">' +
          'Approve <kbd>A</kbd></button>') +
      '<button class="btn btn-secondary" onclick="deskEdit(' + jsq(cur.id) + ')">' +
        'Edit <kbd>E</kbd></button>' +
      '<button class="btn btn-secondary" onclick="outboxAct(' + jsq(cur.id) + ',\'reject\')">' +
        'Reject <kbd>R</kbd></button>';

  return '<div class="desk">' +
    '<div class="desk-list">' + rail + '</div>' +
    '<div class="desk-pane">' +
      '<div class="to-line">To <b>' + escHtml(cur.to_email) + '</b>' +
        '<span class="tag">' + (cur.kind === 'reply' ? 'Reply' : 'Email ' + escHtml(String(cur.step))) + '</span>' +
        '<span class="muted">sends ' + formatDate(cur.send_at) + '</span></div>' +
      renderDeskContext(cur.context, cur.id) +
      renderClaimValidation(cur.claim_validation) +
      (heldReason(cur)
        ? '<div class="banner wait desk-held">' + icon('alert') + '<div><b>rFlow held this instead of sending it</b>' +
          '<div>' + escHtml(heldReason(cur)) + '. Read it before approving: text from a website or an ' +
          'email can try to steer what rFlow writes.</div></div></div>'
        : '') +
      draft + footer +
      '<div class="desk-actions">' + actions +
        '<span class="muted" style="font-size:12px;margin-left:auto">' +
          (i + 1) + ' of ' + items.length + '</span>' +
      '</div>' +
    '</div></div>';
}

function deskEdit(id) {
  _desk.editing = id;
  _desk.unsaved = null;
  document.getElementById('outbox-desk').innerHTML = renderDesk(_desk.items, _desk.i);
  if (id) document.getElementById('desk-body').focus();
}

// What's typed survives a re-render (switching tabs and back reloads the desk).
function deskKeep() {
  _desk.unsaved = {
    subject: document.getElementById('desk-subject').value,
    body: document.getElementById('desk-body').value,
  };
}

// While a draft is being edited, nothing else on the desk may act on the
// stored version of it: Save or Cancel first.
function deskBusy() {
  if (!_desk.editing) return false;
  showToast('Save or cancel your edit first.', 'error');
  return true;
}

async function deskSave(id) {
  const subject = document.getElementById('desk-subject').value.trim();
  const body = document.getElementById('desk-body').value.trim();
  if (!subject || !body) { showToast('Subject and body are both required.', 'error'); return; }
  let data = null;
  try {
    const r = await authFetch('/api/outbox/' + encodeURIComponent(id) + '/edit', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({subject: subject, body: body}),
    });
    if (await lockIfRefused(r)) return;
    data = await r.json();
  } catch {}
  if (data && data.success) {
    _desk.editing = null;
    _desk.unsaved = null;
    showToast('Saved. Still waiting for your approval.', 'success');
    loadOutbox();
  } else {
    showToast((data && data.message) || 'Save failed.', 'error');
  }
}

function deskGo(n) {
  if (n < 0 || n >= _desk.items.length || deskBusy()) return;
  _desk.i = n;
  document.getElementById('outbox-desk').innerHTML = renderDesk(_desk.items, n);
}

// Keyboard review. Ignored while typing into a field, so Settings still works.
document.addEventListener('keydown', e => {
  if (currentTab !== 'outbox' || e.metaKey || e.ctrlKey || e.altKey) return;
  // Mid-edit, A would approve the stored draft, not what's typed. Only
  // Escape (cancel) works until the edit is saved or cancelled.
  if (_desk.editing) {
    const typing = /^(input|textarea)$/i.test(e.target.tagName || '');
    if (e.key === 'Escape') { e.preventDefault(); deskEdit(null); }
    else if (!typing && 'jkare'.includes(e.key.toLowerCase())) { e.preventDefault(); deskBusy(); }
    return;
  }
  const tag = (e.target.tagName || '').toLowerCase();
  if (tag === 'input' || tag === 'textarea' || e.target.isContentEditable) return;
  const cur = _desk.items[_desk.i];
  const k = e.key.toLowerCase();
  if (k === 'j') { e.preventDefault(); deskGo(_desk.i + 1); }
  else if (k === 'k') { e.preventDefault(); deskGo(_desk.i - 1); }
  else if (k === 'a' && cur) { e.preventDefault(); outboxAct(cur.id, 'approve'); }
  else if (k === 'r' && cur) { e.preventDefault(); outboxAct(cur.id, 'reject'); }
  else if (k === 'e' && cur) { e.preventDefault(); deskEdit(cur.id); }
});

async function outboxAct(id, action) {
  if (deskBusy()) return;
  const data = await api('/api/outbox/' + encodeURIComponent(id) + '/' + action, {method: 'POST'});
  if (data && data.success) showToast(action === 'approve' ? 'Approved — will send on schedule.' : 'Rejected.', 'success');
  else showToast(failMsg(data, 'Action failed.'), 'error');
  loadOutbox();
}

async function outboxApproveAll() {
  if (deskBusy()) return;
  const data = await api('/api/outbox/approve-all', {method: 'POST'});
  if (data && data.success) showToast('Approved ' + data.approved + ' eligible email(s).' +
    (data.blocked_authorization
      ? ' ' + data.blocked_authorization + ' blocked for missing authorization or email verification.'
      : '') + (data.held
    ? ' ' + data.held + ' rFlow held ' + (data.held === 1 ? 'is' : 'are') + ' left for you to read and approve one by one.'
    : ''), 'success');
  else showToast(failMsg(data, 'Approve-all failed.'), 'error');
  loadOutbox();
}

async function sendingToggle(action) {
  const data = await api('/api/sending/' + action, {method: 'POST'});
  if (data && data.success) showToast(action === 'pause' ? 'Sending paused.' : 'Sending resumed.', 'success');
  else showToast(failMsg(data, action === 'pause' ? 'Could not pause sending.' : 'Could not resume sending.'), 'error');
  loadOutbox();
}

const COMPANIES_PER_PAGE = 50;
let _companiesPage = 0;

async function loadCompanies() {
  companyDrill = false;
  const el = document.getElementById('companies-list');
  const data = await api('/api/companies');
  if (!data) { el.innerHTML = offlineState(); return; }
  _companies = data;
  if (!data.length) {
    el.innerHTML = emptyState(icon('companies'), 'No companies yet',
      'Confirm your <b>Signals</b>, then find businesses on the <b>Discover</b> tab. ' +
      'OpenStreetMap is free and needs no account.');
    return;
  }
  renderCompaniesPage(_companiesPage);
}

function renderCompaniesPage(page) {
  const el = document.getElementById('companies-list');
  const data = _companies;
  const pages = Math.max(1, Math.ceil(data.length / COMPANIES_PER_PAGE));
  _companiesPage = Math.min(Math.max(0, page), pages - 1);
  const start = _companiesPage * COMPANIES_PER_PAGE;
  let html = '<div class="table-card"><table class="nowrap"><thead><tr><th>Company</th>' +
    '<th title="Company fit, 0-100: sector, decision maker, reachability, buying signal. Hover a score for why.">Fit</th>' +
    '<th title="Hover a status for why the company was or wasn\'t contacted">Status</th>' +
    '<th>Industry</th><th>Location</th><th class="num">Contacts</th><th>Added</th></tr></thead><tbody>';
  data.slice(start, start + COMPANIES_PER_PAGE).forEach((c, j) => {
    const i = start + j;
    const fitTitle = (c.fit_explanation
      ? 'Priority: ' + c.fit_explanation.priority + '. '
      : '') + (c.fit_reasons || []).join(' · ');
    const website = c.website || (c.domain ? 'https://' + c.domain : '');
    const domain = safeHref(website)
      ? '<a href="' + safeHref(website) + '" target="_blank" rel="noopener noreferrer" onclick="event.stopPropagation()">' +
        escHtml(c.domain || website.replace(/^https?:\/\//i, '')) + '</a>'
      : escHtml(c.domain);
    html += '<tr class="clickable" onclick="showCompanyContacts(' + i + ')">' +
      '<td><div class="cell-stack"><span class="cell-main">' + escHtml(c.name) + '</span>' +
        '<span class="cell-sub">' + domain + '</span></div></td>' +
      '<td title="' + escHtml(fitTitle) + '">' +
        (typeof c.fit === 'number' ? meterHtml(c.fit) : '') + '</td>' +
      '<td title="' + escHtml(c.register_why || '') + '">' + escHtml(c.register_status || '') + '</td>' +
      '<td>' + (c.industry ? '<span class="tag">' + escHtml(c.industry) + '</span>' : '') + '</td>' +
      '<td>' + escHtml(c.location) + '</td>' +
      '<td class="num">' + (c.contact_count || 0) + '</td>' +
      '<td class="muted">' + relTime(c.created_at) + '</td></tr>';
  });
  const pager = pages > 1
    ? ' &nbsp; <button class="btn btn-ghost btn-sm" ' + (_companiesPage === 0 ? 'disabled ' : '') +
        'onclick="renderCompaniesPage(' + (_companiesPage - 1) + ')">&larr; Prev</button> ' +
      'Page ' + (_companiesPage + 1) + ' of ' + pages +
      ' <button class="btn btn-ghost btn-sm" ' + (_companiesPage >= pages - 1 ? 'disabled ' : '') +
        'onclick="renderCompaniesPage(' + (_companiesPage + 1) + ')">Next &rarr;</button>'
    : '';
  el.innerHTML = html + '</tbody></table></div>' +
    '<div class="table-foot">' + (start + 1) + '–' + Math.min(start + COMPANIES_PER_PAGE, data.length) +
    ' of ' + data.length + ' compan' + (data.length === 1 ? 'y' : 'ies') + pager + '</div>';
}

// Basic facts about one company, above its contacts: where it came from,
// why it fits, what's been done, and what rFlow saw on its own site.
function companyInfoCard(company, profile) {
  const c = (profile && profile.company) || company;
  const reg = (profile && profile.register) || {};
  const obs = (profile && profile.observations) || [];
  const fitExplanation = reg.fit_explanation || company.fit_explanation || {};
  const link = (url, text) => safeHref(url)
    ? '<a href="' + safeHref(url) + '" target="_blank" rel="noopener noreferrer">' + escHtml(text || url) + '</a>'
    : escHtml(text || url || '');
  const website = c.website || (c.domain ? 'https://' + c.domain : '');
  const row = (k, v) => v ? '<tr><td class="muted" style="width:170px;vertical-align:top">' + k +
    '</td><td style="white-space:normal">' + v + '</td></tr>' : '';
  const dimension = (label, item) => {
    if (!item) return '';
    const sources = (item.source_urls || []).map(url => link(url, url)).join(', ');
    return '<div><b>' + escHtml(label) + ':</b> ' + escHtml(item.status || 'unknown') +
      (sources ? ' — ' + sources : '') + '</div>';
  };
  const fitDetail = fitExplanation.dimensions
    ? '<b>Priority: ' + escHtml(fitExplanation.priority || 'unknown') + '</b>' +
      dimension('Company suitability', fitExplanation.dimensions.company_suitability) +
      dimension('Contact quality', fitExplanation.dimensions.contact_quality) +
      dimension('Business opportunity', fitExplanation.dimensions.business_opportunity) +
      dimension('Engagement', fitExplanation.dimensions.engagement)
    : '';
  const latest = {};
  for (const o of obs) {
    const key = o.signal_code + '|' + (o.value_text || o.value_num);
    if (!latest[key] && (o.value_text || o.value_num !== null)) latest[key] = o;
  }
  const by = code => Object.values(latest).filter(o => o.signal_code === code);
  const list = (items, max) => items.slice(0, max).map(o =>
    (o.evidence_url ? link(o.evidence_url, o.value_text || String(o.value_num)) : escHtml(o.value_text || String(o.value_num)))
  ).join('<br>');
  const people = by('DECISION_MAKER_TITLE').length ? by('DECISION_MAKER_TITLE') : by('CONTACT_FOUND');
  const form = by('CONTACT_FORM_URL')[0];
  const publicContacts = by('BUSINESS_CONTACT').map(o => {
    try {
      const finding = JSON.parse(o.value_text);
      return escHtml(finding.kind || 'contact') + ': ' + link(o.evidence_url, finding.value) +
        ' <span class="muted">' + escHtml((o.observed_at || '').slice(0, 16)) + '</span>';
    } catch {
      return '<span class="muted">Unreadable contact finding; review the observation.</span>';
    }
  }).slice(0, 12).join('<br>');
  const attempt = ((profile && profile.profile_attempts) || [])[0];
  const shown = new Set(['DECISION_MAKER_TITLE', 'CONTACT_FOUND', 'CONTACT_FORM_URL', 'BUSINESS_CONTACT', 'HIRING_ROLE', 'FOUND_IN_SERP', 'TECH_STACK']);
  const other = Object.values(latest).filter(o => !shown.has(o.signal_code));
  let html = '<div class="card" style="margin-bottom:16px"><div class="card-head"><h3>' + escHtml(c.name || c.domain) + '</h3>' +
    '<span class="meta">' + (typeof company.fit === 'number' ? 'Fit ' + company.fit + ' / 100' : '') + '</span></div>' +
    '<table><tbody>' +
    row('Website', link(website, c.domain || website)) +
    row('Sector', escHtml(c.industry)) +
    row('Area', escHtml(c.location)) +
    row('Profile outcome', attempt ? escHtml(attempt.status + ' · identity: ' + attempt.identity_status +
      (attempt.error ? ' · ' + attempt.error : '')) : 'Not yet checked') +
    row('Public contacts', publicContacts) +
    row('Why selected', escHtml(reg.why_selected || (company.fit_reasons || []).join(' · '))) +
    row('Status', '<b>' + escHtml(reg.status || company.register_status || '') + '</b>' +
      (reg.why_not_contacted || company.register_why ? ' — ' + escHtml(reg.why_not_contacted || company.register_why) : '')) +
    row('Evidence-based qualification', fitDetail) +
    row('People named on site', list(people, 8)) +
    row('Contact form', form ? link(form.value_text, form.value_text) : '') +
    row('Hiring', list(by('HIRING_ROLE'), 6)) +
    row('Tech on website', escHtml(by('TECH_STACK').map(o => o.value_text).slice(0, 1).join(''))) +
    row('Other signals', other.slice(0, 8).map(o => escHtml(o.label) + ': ' +
      escHtml(o.value_text || String(o.value_num))).join('<br>')) +
    row('Found via', c.source_url ? link(c.source_url, 'search result') + ' · ' + escHtml(c.source || '') : escHtml(c.source || '')) +
    row('First found', escHtml((c.created_at || '').slice(0, 10))) +
    '</tbody></table></div>';
  return html;
}

async function showCompanyContacts(index) {
  const company = _companies[index];
  if (!company) return;
  companyDrill = true;
  const el = document.getElementById('companies-list');
  const [data, profile] = await Promise.all([
    api('/api/companies/' + encodeURIComponent(company.id) + '/contacts'),
    api('/api/companies/' + encodeURIComponent(company.id) + '/profile'),
  ]);
  let html = '<button class="btn btn-ghost btn-sm" onclick="loadCompanies()" style="margin-bottom:12px">' +
    '&larr; All companies</button>' + companyInfoCard(company, profile) +
    '<div class="card flush"><div class="card-head"><h3>Contacts</h3>' +
    '<span class="meta">' + escHtml([company.industry, company.location].filter(Boolean).join(' · ')) + '</span></div>';
  if (!data || !data.length) {
    html += '<div class="empty"><div class="copy">No contacts found at this company yet.</div></div></div>';
  } else {
    html += '<table><thead><tr><th>Name</th><th>Email</th><th>Phone</th><th>LinkedIn</th><th>Status</th><th>Source</th></tr></thead><tbody>';
    for (const p of data) {
      const phoneIcon = p.phone_verified ? ' <span class="muted">&#10003;</span>' : '';
      html += '<tr><td><div class="cell-row"><span class="avatar">' + initials(p.first_name, p.last_name) + '</span>' +
          '<div class="cell-stack"><span class="cell-main">' + escHtml(p.first_name) + ' ' + escHtml(p.last_name) + '</span>' +
          '<span class="cell-sub">' + escHtml(p.title) + '</span></div></div></td>' +
        '<td>' + escHtml(p.email) + emailTag(p) + '</td>' +
        '<td>' + escHtml(p.phone) + phoneIcon + '</td>' +
        '<td>' + (safeHref(p.linkedin_url) ? '<a href="' + safeHref(p.linkedin_url) + '" target="_blank" rel="noopener noreferrer">Profile</a>' : '') + '</td>' +
        '<td>' + badge(p.status) + '</td><td class="muted">' + sourceLabel(p.source) + '</td></tr>';
    }
    html += '</tbody></table></div>';
  }
  el.innerHTML = html;
}

async function submitFeedback(entityType, entityId, promptText) {
  const comment = prompt(promptText || 'Add your feedback:');
  if (!comment) return;
  const data = await api('/api/feedback', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({entity_type: entityType, entity_id: entityId, comment: comment})
  });
  if (data && data.success) showToast(entityType === 'campaign'
    ? 'Saved. rFlow follows it in the emails it writes from now on.'
    : 'Saved. rFlow uses it if it writes this person\'s first email (Gmail, SMTP or Microsoft 365).', 'success');
  else showToast((data && data.message) || 'Could not save feedback.', 'error');
}

function fbProspect(i) {
  const p = _prospects[i];
  if (p) submitFeedback('contact', p.id, 'Anything rFlow should know before writing to this person?');
}

function fbCampaign(i) {
  const c = _campaigns[i];
  if (c) submitFeedback('campaign', c.id, 'What should rFlow do differently in the emails it writes next? (e.g. "shorter; don\'t mention reviews")');
}

// Search and status filter live outside the table, so the 15-second refresh
// re-renders rows without losing what you typed.
let _contactQuery = '', _contactFilter = 'all';
const CONTACT_FILTERS = [
  ['all', 'All', null],
  ['todo', 'To write', ['new', 'queued']],
  ['contacted', 'Contacted', ['contacted']],
  ['replied', 'Replied', ['replied', 'interested', 'meeting']],
  ['closed', 'Closed out', null],
];

async function loadProspects() {
  const el = document.getElementById('prospects-table');
  const data = await api('/api/prospects');
  if (!data) { el.innerHTML = offlineState(); return; }
  _prospects = data;
  if (!data.length) {
    el.innerHTML = emptyState(icon('contacts'), 'No contacts yet',
      'rFlow hasn\'t found any prospects. Once it\'s running, the Scout agent searches the web for people matching your ideal customer profile in <b>rflow.yaml</b>.');
    return;
  }
  if (!document.getElementById('contact-rows')) {
    el.innerHTML = '<div class="toolbar">' +
      '<label class="search">' + icon('discover') +
        '<input class="form-input" id="contact-search" type="search" placeholder="Search name, company, email" ' +
        'aria-label="Search contacts" oninput="_contactQuery=this.value;renderContacts()"></label>' +
      '<div class="segmented" id="contact-filters" role="group" aria-label="Filter by status"></div>' +
      '</div><div id="contact-rows"></div>';
    // A rebuild after an offline blip must show the search still applied.
    document.getElementById('contact-search').value = _contactQuery;
  }
  renderContacts();
}

function contactMatches(p, f) {
  const known = ['new', 'queued', 'contacted', 'replied', 'interested', 'meeting'];
  if (f === 'all') return true;
  if (f === 'closed') return !known.includes(p.status);
  const hit = CONTACT_FILTERS.find(x => x[0] === f);
  return !!(hit && hit[2] && hit[2].includes(p.status));
}

function setContactFilter(f) { _contactFilter = f; renderContacts(); }

function renderContacts() {
  const rowsEl = document.getElementById('contact-rows');
  const filtersEl = document.getElementById('contact-filters');
  if (!rowsEl) return;
  const q = _contactQuery.trim().toLowerCase();
  const found = p => !q || [p.first_name, p.last_name, p.company, p.email, p.title].join(' ').toLowerCase().includes(q);
  filtersEl.innerHTML = CONTACT_FILTERS.map(f =>
    '<button class="' + (f[0] === _contactFilter ? 'on' : '') + '" aria-pressed="' + (f[0] === _contactFilter) + '" onclick="setContactFilter(\'' + f[0] + '\')">' +
      f[1] + ' <span class="n">' + _prospects.filter(p => contactMatches(p, f[0]) && found(p)).length + '</span></button>'
  ).join('');

  const rows = _prospects.map((p, i) => [p, i]).filter(([p]) => contactMatches(p, _contactFilter) && found(p));
  if (!rows.length) {
    rowsEl.innerHTML = '<div class="table-card">' + emptyState(icon('discover'), 'No matches',
      'Nothing matches that search and filter.') + '</div>';
    return;
  }
  let html = '<div class="table-card"><table class="nowrap"><thead><tr><th>Name</th><th>Company</th><th>Email</th>' +
    '<th>Score</th><th>Status</th><th>Source</th><th>Added</th><th></th></tr></thead><tbody>';
  for (const [p, i] of rows) {
    html += '<tr><td><div class="cell-row"><span class="avatar">' + initials(p.first_name, p.last_name) + '</span>' +
        '<div class="cell-stack"><span class="cell-main">' + escHtml(p.first_name) + ' ' + escHtml(p.last_name) + '</span>' +
        '<span class="cell-sub">' + escHtml(p.title) + '</span></div></div></td>' +
      '<td>' + escHtml(p.company) + '</td>' +
      '<td><div class="cell-stack"><span>' + escHtml(p.email) + '</span>' +
        '<span class="cell-sub">' + [emailTag(p).trim(), p.phone ? escHtml(p.phone) +
          (p.phone_verified ? ' <span class="verified" title="Phone verified">&#10003;</span>' : '') : '']
          .filter(Boolean).join(' · ') + '</span>' +
        '</div></td>' +
      '<td>' + (p.score || p.score === 0 ? meterHtml(p.score) : '') + '</td>' +
      '<td>' + badge(p.status) + '</td>' +
      '<td class="muted">' + sourceLabel(p.source) + '</td>' +
      '<td class="muted" style="white-space:nowrap">' + relTime(p.created_at) + '</td>' +
      '<td><div class="cell-row">' + (p.status === 'opted_out' || p.opt_out_undone || _optOut.id === p.id
        ? '<button class="btn btn-ghost btn-sm" onclick="toggleOptOut(' + i + ')" ' +
          'aria-expanded="' + (_optOut.id === p.id) + '" title="What made rFlow stop emailing them">' +
          (p.status === 'opted_out' ? 'Why?' : 'Opt-out history') + '</button>' : '') +
        '<button class="btn btn-ghost btn-sm row-action" onclick="fbProspect(' + i + ')" ' +
        'title="Leave feedback on this contact">Feedback</button></div></td></tr>';
    if (_optOut.id === p.id) html += '<tr class="detail-row"><td colspan="8">' + optOutPanel(p) + '</td></tr>';
  }
  rowsEl.innerHTML = html + '</tbody></table></div>' +
    '<div class="table-foot">' + rows.length + ' of ' + _prospects.length + ' contacts</div>';
}

// Why someone is opted out, and undoing it. rFlow never moves anyone off
// "opted out" on its own, so a mistaken one (a bare "stop" that meant
// something else) needs you: see what triggered it, then undo it here.
let _optOut = {id: null, data: null, armed: false, busy: false};
const OPT_OUT_RULES = {
  phrase: 'Matched an opt-out phrase',
  no_thanks: 'Matched “no thanks”',
  only_words: 'Their reply was only an opt-out word',
  model: 'The model’s judgement (no phrase matched)',
};

async function toggleOptOut(i) {
  const p = _prospects[i];
  if (!p) return;
  if (_optOut.id === p.id) { _optOut = {id: null, data: null, armed: false, busy: false}; renderContacts(); return; }
  _optOut = {id: p.id, data: null, armed: false, busy: false};
  renderContacts();
  const data = await api('/api/prospects/' + encodeURIComponent(p.id) + '/opt-out');
  if (_optOut.id !== p.id) return;   // closed or switched meanwhile
  _optOut.data = data || {error: true};
  renderContacts();
}

function optOutPanel(p) {
  const d = _optOut.data;
  const name = escHtml([p.first_name, p.last_name].filter(Boolean).join(' ') || p.email);
  if (!d) return '<div class="optout-panel muted">Loading…</div>';
  if (d.error) return '<div class="optout-panel muted">Couldn’t load the opt-out record. Try again.</div>';
  let html = '<div class="optout-panel"><h4>' + (d.opted_out ? 'Why rFlow stopped emailing ' : 'Opt-out history for ') +
    name + '</h4>';
  if (d.recorded) {
    html += '<p>' + escHtml(d.why) + '</p><div class="optout-meta">' +
      escHtml(own(OPT_OUT_RULES, d.rule) || d.rule || '') + (d.at ? ' · ' + relTime(d.at) : '') + '</div>';
  } else if (d.opted_out || (d.history || []).length) {
    html += '<p>They opted out before rFlow kept a record of why.' +
      (d.message ? ' The last thing they wrote:' : ' There’s no reply from them on file.') + '</p>';
  }
  if (d.message) {
    html += '<div class="thread-msg received"><div class="sender">' + escHtml(p.first_name || 'They') +
      (d.at ? ' &middot; ' + relTime(d.at) : '') + '</div>' + escHtml(d.message) + '</div>';
  }
  const undone = (d.history || []).filter(h => h.action === 'opt_out_undone');
  if (undone.length) {
    html += '<div class="optout-meta">' + undone.map(h => 'You undid an opt-out ' + relTime(h.at)).join(' · ') + '</div>';
  }
  if (!d.opted_out) {
    html += '<div class="convo-actions"><span class="muted">Not opted out now (' +
      escHtml(statusMeta(d.status).label) + ').</span></div>';
  } else if (_optOut.armed) {
    html += '<div class="convo-actions"><span class="muted">rFlow will treat them as having replied. Nothing is ' +
      'sent automatically, emails the opt-out cancelled stay cancelled, and rFlow’s answer to their next ' +
      'reply waits for your approval, even on autopilot. Only undo it if they didn’t mean to opt out.</span>' +
      '<button class="btn btn-primary btn-sm" onclick="undoOptOut()"' + (_optOut.busy ? ' disabled' : '') +
        '>Confirm undo</button>' +
      '<button class="btn btn-ghost btn-sm" onclick="_optOut.armed=false;renderContacts()">Cancel</button></div>';
  } else {
    html += '<div class="convo-actions"><button class="btn btn-secondary btn-sm" ' +
      'onclick="_optOut.armed=true;renderContacts()">Undo opt-out</button></div>';
  }
  return html + '</div>';
}

async function undoOptOut() {
  const id = _optOut.id;
  if (!id || _optOut.busy) return;
  _optOut.busy = true;
  renderContacts();
  const res = await api('/api/prospects/' + encodeURIComponent(id) + '/opt-out/undo', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({confirm: true}),
  });
  if (res && res.success) showToast('Opt-out undone. They’re marked as replied; rFlow sends nothing on its own.', 'success');
  else showToast(failMsg(res, 'Could not undo the opt-out. Try again.'), 'error');
  if (_optOut.id !== id) return;
  _optOut.armed = false;
  _optOut.busy = false;
  _optOut.data = await api('/api/prospects/' + encodeURIComponent(id) + '/opt-out') || {error: true};
  loadProspects();
}

// From a conversation: the contact, with the opt-out record open.
async function showOptOut(prospectId, email) {
  goTab('prospects');
  _contactQuery = email || '';
  const search = document.getElementById('contact-search');
  if (search) search.value = _contactQuery;
  await loadProspects();
  const i = _prospects.findIndex(p => p.id === prospectId);
  if (i >= 0 && _optOut.id !== prospectId) toggleOptOut(i);
}

// Opens a filled-in compose window in whatever Gmail account the browser is
// logged into. Nothing is sent from here — the user reads it and presses Send.
// Same values as the Sender's _render, so a hand-sent email reads the same.
function fillMergeVars(text, r) {
  const inbox = r.source === 'company_inbox';
  const vals = {
    first_name: r.first_name || (inbox ? 'there' : ''), last_name: r.last_name || '',
    company: r.company || '', title: r.title || '',
    personalization: r.personalization_notes || '',
  };
  return String(text || '').replace(/\{\{\s*(\w+)\s*\}\}/g, (m, k) => {
    k = k.toLowerCase();
    return Object.prototype.hasOwnProperty.call(vals, k) ? vals[k] : m;
  });
}

let _gmailBusy = false;  // one compose window per click, never two

async function openInGmail(ci, si, ri) {
  if (_gmailBusy) return;
  const c = _campaigns[ci];
  const step = c && (c.sequence || [])[si];
  const r = c && (c.recipients || [])[ri];
  if (!step || !r) return;
  // Cold email carries the postal address and opt-out line, sent by hand too.
  const filled = fillMergeVars(step.body, r).trimEnd();
  const body = filled + (c.footer && !filled.endsWith(c.footer) ? '\n\n' + c.footer : '');
  // authuser picks the Google account rFlow sends as, not just whichever
  // one the browser happens to be signed into.
  const url = 'https://mail.google.com/mail/?view=cm&fs=1' +
    (c.send_as ? '&authuser=' + encodeURIComponent(c.send_as) : '') +
    '&to=' + encodeURIComponent(r.email) +
    '&su=' + encodeURIComponent(fillMergeVars(step.subject, r)) +
    '&body=' + encodeURIComponent(body);
  const left = /\{\{\s*\w+\s*\}\}/.test(fillMergeVars(step.subject, r) + fillMergeVars(step.body, r));
  // No 'noopener' feature string: with it window.open always returns null,
  // so a blocked pop-up could not be told apart from a successful one. The
  // tab opens blank right away (inside the click, so it isn't blocked) and
  // only gets the draft once the send is recorded.
  const w = window.open('', '_blank');
  if (!w) {
    showToast('Your browser blocked the Gmail tab. Allow pop-ups for this page and click again.', 'error');
    return;
  }
  w.opener = null;
  // Record the send BEFORE the user can press Send in Gmail, so rFlow can
  // never email them as well — not even if they forget to tick the box.
  _gmailBusy = true;
  let claimed = r.sent_by_hand;
  try { if (!claimed) claimed = await markSent(ci, ri, true); } finally { _gmailBusy = false; }
  if (!claimed) { w.close(); return; }
  w.location.href = url;
  if (left) showToast('This draft still has a {{placeholder}} in it. Fix it in Gmail before sending.', 'error');
}

async function markSent(ci, ri, sent) {
  const r = (_campaigns[ci] && _campaigns[ci].recipients || [])[ri];
  if (!r) return;
  let res = null;
  try {
    const resp = await authFetch('/api/prospects/' + encodeURIComponent(r.id) + '/sent', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({sent}),
    });
    if (await lockIfRefused(resp)) return;
    res = await resp.json();
  } catch {}
  const ok = !!(res && res.success);
  if (!ok) showToast((res && res.message) || 'Could not save that. Try again.', 'error');
  else if (!sent && res.sent) showToast('They already replied, so this stays marked as sent.');
  else showToast(sent ? 'Marked as sent by you.' : 'Unmarked.', 'success');
  loadCampaigns();
  // True only when this call changed it: a status means they replied or
  // opted out, 'already' means another click or tab got there first.
  return ok && sent === !!res.sent && !res.status && !res.already;
}

// Where a campaign's people stand, as one stacked bar.
function campaignProgress(c) {
  const rs = c.recipients || [];
  if (!rs.length) return '';
  const count = st => rs.filter(r => st.includes(r.status)).length;
  const parts = [
    ['Contacted', count(['contacted']), 'c-accent'],
    ['Replied', count(['replied']), 'c-active'],
    ['Interested', count(['interested', 'meeting']), 'c-good'],
    ['Waiting', count(['new', 'queued']), 'c-accent-soft'],
  ];
  const closed = rs.length - parts.reduce((x, p) => x + p[1], 0);
  if (closed > 0) parts.push(['Closed out', closed, 'c-idle']);
  return '<div class="campaign-progress"><div class="bar" role="img" aria-label="Where this campaign\'s people stand">' +
    parts.filter(p => p[1]).map(p => '<span class="' + p[2] + '" style="width:' + (100 * p[1] / rs.length) +
      '%" title="' + p[0] + ': ' + p[1] + '"></span>').join('') + '</div>' +
    '<div class="campaign-legend">' + parts.filter(p => p[1]).map(p =>
      '<span><i class="' + p[2] + '"></i>' + p[0] + ' <b>' + p[1] + '</b></span>').join('') + '</div></div>';
}

async function loadCampaigns() {
  const el = document.getElementById('campaigns-list');
  const data = await api('/api/campaigns');
  if (!data) { el.innerHTML = offlineState(); return; }
  _campaigns = data;
  if (!data.length) {
    el.innerHTML = emptyState(icon('campaigns'), 'No campaigns yet',
      'The Writer agent hasn\'t drafted any sequences. It kicks in automatically once rFlow has scored prospects to write for.');
    return;
  }
  let html = '';
  data.forEach((c, i) => {
    let stepsHtml = '';
    (c.sequence || []).forEach((step, s) => {
      const sendBtns = (c.recipients || []).map((r, ri) => {
        // Only offered when rFlow can't send itself and this person can
        // still be emailed (the server decides: can_send_by_hand).
        if (r.sent_by_hand) {
          const tick = '<label style="display:inline-flex;align-items:center;gap:4px;font-size:13px;cursor:pointer">' +
            '<input type="checkbox" checked onchange="markSent(' + i + ',' + ri + ',this.checked)"> ' +
            '&#10003; Sent by you</label>';
          if (s === 0) return '<span class="rcpt-who">' + escHtml(r.email) + '</span>' + tick;
          // Follow-ups are the user's too: rFlow never emails someone they emailed.
          return '<span class="rcpt-who">' + escHtml(r.email) + '</span>' +
            '<button class="btn btn-secondary btn-sm" onclick="openInGmail(' + i + ',' + s + ',' + ri + ')">' +
            'Open in Gmail</button>' +
            '<span class="muted" style="font-size:12px">rFlow won\'t send follow-ups to people you emailed yourself.</span>';
        }
        if (s !== 0) return '';
        if (!r.can_send_by_hand) {
          // rFlow sends here; this only records an email the user already sent.
          return r.can_mark_sent
            ? '<label class="muted" style="display:inline-flex;align-items:center;gap:4px;font-size:12px;cursor:pointer">' +
              '<input type="checkbox" onchange="markSent(' + i + ',' + ri + ',this.checked)"> ' +
              'I already emailed ' + escHtml(r.email) + ' myself</label>'
            : '';
        }
        const risky = r.email_status === 'risky'
          ? ' <span class="mini t-waiting">Catch-all, may bounce</span>' : '';
        return '<span class="rcpt-who">' + escHtml(r.email) + risky + '</span>' +
          '<button class="btn btn-secondary btn-sm" onclick="openInGmail(' + i + ',' + s + ',' + ri + ')">' +
          'Open in Gmail</button>' +
          '<label><input type="checkbox" onchange="markSent(' + i + ',' + ri + ',this.checked)"> Mark as sent</label>'
      }).filter(Boolean).map(x => '<div class="rcpt">' + x + '</div>').join('');
      stepsHtml += '<div class="email-step"><span class="step-dot">' + escHtml(String(step.step || '?')) + '</span>' +
        '<div><div class="step-num">' + (s === 0 ? 'First email' : 'Follow-up') +
        (step.delay_days ? ' &middot; ' + escHtml(String(step.delay_days)) + ' days after the last' : '') + '</div>' +
        '<div class="subject">' + escHtml(step.subject) + '</div>' +
        '<div class="body">' + escHtml(step.body) + '</div>' +
        (sendBtns ? '<div class="step-actions">' + sendBtns + '</div>' : '') +
        '</div></div>';
    });
    const pc = (c.prospect_ids || []).length;
    html += '<div class="campaign-card"><div class="campaign-top">' +
      '<div class="campaign-title"><h3>' + escHtml(c.name || 'Untitled Campaign') + '</h3>' +
        '<button class="btn btn-ghost btn-sm" onclick="fbCampaign(' + i + ')">Feedback</button></div>' +
      '<div class="meta">' + badge(c.status) + '<span>' + pc + ' prospect' + (pc !== 1 ? 's' : '') + '</span>' +
        '<span>' + (c.sequence || []).length + ' emails</span><span>Created ' + relTime(c.created_at) + '</span></div>' +
      campaignProgress(c) + '</div>' +
      '<div class="sequence">' +
      (stepsHtml || '<p class="muted" style="font-size:13px;padding-top:16px">No email steps in this campaign.</p>') + '</div></div>';
  });
  el.innerHTML = html;
}

// The whole exchange in order: rFlow's cold emails (from the Outbox), the
// replies, rFlow's answers, and any answer still waiting for approval.
let _convos = [], _convoFilter = 'needs';
const STAGE_LABELS = {
  initial_outreach: 'Outreach', engaged: 'Engaged', qualifying: 'Qualifying', presenting: 'Presenting',
  negotiating: 'Negotiating', closing: 'Closing', closed_won: 'Won', closed_lost: 'Lost',
};
const CONVO_FILTERS = [
  ['needs', 'Needs you', c => !!c.draft || c.status === 'needs_human'],
  ['open', 'Open', c => c.status !== 'closed' && c.status !== 'awaiting_reply'],
  ['awaiting', 'Awaiting reply', c => c.status === 'awaiting_reply'],
  ['closed', 'Closed', c => c.status === 'closed'],
  ['all', 'All', () => true],
];

async function loadConversations() {
  const el = document.getElementById('conversations-list');
  const data = await api('/api/conversations?awaiting=1');
  if (!data) { el.innerHTML = offlineState(); return; }
  _convos = data;
  if (!data.length) {
    el.innerHTML = emptyState(icon('conversations'), 'No conversations yet',
      'No prospects have replied so far. When they do, the Handler agent classifies each reply and responds — every thread shows up here.');
    return;
  }
  // Open on "Needs you" only when something needs you.
  if (_convoFilter === 'needs' && !data.some(CONVO_FILTERS[0][2]))
    _convoFilter = data.some(CONVO_FILTERS[1][2]) ? 'open' : 'all';
  renderConversations();
}

function setConvoFilter(f) { _convoFilter = f; renderConversations(); }

function renderConversations() {
  const el = document.getElementById('conversations-list');
  const filter = CONVO_FILTERS.find(f => f[0] === _convoFilter) || CONVO_FILTERS[CONVO_FILTERS.length - 1];
  const bar = '<div class="toolbar"><div class="segmented" role="group" aria-label="Filter conversations">' +
    CONVO_FILTERS.map(f => '<button class="' + (f[0] === filter[0] ? 'on' : '') + '" aria-pressed="' + (f[0] === filter[0]) +
      '" onclick="setConvoFilter(\'' + f[0] + '\')">' + f[1] + ' <span class="n">' +
      _convos.filter(f[2]).length + '</span></button>').join('') + '</div></div>';
  // Handed-to-you first, then drafts waiting; otherwise newest first (as served).
  const rank = c => c.status === 'needs_human' ? 0 : c.draft ? 1 : 2;
  const shown = _convos.filter(filter[2]).map((c, i) => [c, i])
    .sort((a, b) => rank(a[0]) - rank(b[0]) || a[1] - b[1]).map(x => x[0]);
  if (!shown.length) {
    el.innerHTML = bar + '<div class="card">' + emptyState(icon('check'), 'Nothing here',
      'No conversation matches this filter.') + '</div>';
    return;
  }
  el.innerHTML = bar + shown.map(convoCard).join('');
}

function handoffSummaryHtml(h) {
  if (!h || typeof h !== 'object') return '';
  const identity = [h.customer_name, h.company, h.contact].filter(Boolean).join(' · ');
  const list = (label, values) => Array.isArray(values) && values.length
    ? '<p><b>' + label + ':</b> ' + values.map(escHtml).join('; ') + '</p>' : '';
  const interests = (h.solution_interest || []).map(code => ({
    virtual_reception: 'Virtual reception',
    sim_connection_or_supply: 'SIM connection or supply',
    additional_or_custom_feature: 'Additional/custom feature',
  }[code] || code));
  const stated = h.customer_stated || {};
  const statedFacts = Object.entries(stated)
    .filter(([, fact]) => fact && fact.value)
    .flatMap(([key, fact]) => {
      const label = ({
        business_type: 'Business type',
        virtual_reception_interest: 'Virtual reception interest',
        current_phone_number_interest: 'Current phone number',
        sim_connection_interest: 'SIM connection interest',
        sim_purchase_interest: 'SIM purchase interest',
        pricing_request: 'Pricing request',
        discount_request: 'Discount request',
        demo_interest: 'Demo interest',
        meeting_request: 'Meeting requested',
        positive_interest: 'Positive interest',
        additional_feature_interest: 'Additional feature interest',
        collaboration_models_mentioned: 'Collaboration models mentioned',
        credit_conditions_question: 'Credit conditions question',
      }[key] || key);
      const evidence = Array.isArray(fact.evidence) ? fact.evidence : [];
      const detail = evidence.length
        ? ' — ' + evidence.map(escHtml).join('; ')
        : '';
      return ['<p><b>' + label + ':</b> ' +
        escHtml(typeof fact.value === 'string' ? fact.value : 'stated') +
        detail + '</p>'];
    }).join('');
  const requirements = Array.isArray(h.requirements) ? h.requirements.map(item =>
    (item.reason_code ? item.reason_code.replaceAll('_', ' ') + ': ' : '') +
      (item.customer_statement || '')
  ) : [];
  return '<div class="thread-handoff"><div class="sender">' +
    'Human follow-up requested · not a confirmation the customer was contacted</div>' +
    (h.reason ? '<p><b>Reason:</b> ' + escHtml(h.reason) + '</p>' : '') +
    (identity ? '<p><b>Customer:</b> ' + escHtml(identity) + '</p>' : '') +
    (h.business_type ? '<p><b>Business type:</b> ' + escHtml(h.business_type) + '</p>' : '') +
    (h.request ? '<p><b>Request:</b> ' + escHtml(h.request) + '</p>' : '') +
    list('Solution interests', interests) +
    statedFacts +
    (h.sim_connection_requested ? '<p><b>SIM connection:</b> requested</p>' : '') +
    (h.sim_purchase_requested ? '<p><b>SIM supply/purchase:</b> requested</p>' : '') +
    list('Requirements from conversation', requirements) +
    list('Objections', h.objections) +
    list('Already explained', h.already_explained) +
    list('Needs confirmation', h.needs_confirmation) +
    (h.human_action ? '<p><b>Human action:</b> ' + escHtml(h.human_action) + '</p>' : '') +
    (h.next_step ? '<p><b>Next step:</b> ' + escHtml(h.next_step) + '</p>' : '') +
    ((h.priority || h.urgency) === 'urgent'
      ? '<span class="tag">Urgent priority</span>'
      : (h.priority || h.urgency) === 'normal'
        ? '<span class="tag">Normal priority</span>'
        : '') +
    (!h.history_available ? '<p class="muted">No saved conversation history was available; verify context before replying.</p>' : '') +
    '</div>';
}

function convoCard(c) {
  const items = (c.emails || []).map(e => ({ts: e.sent_at, email: e}))
    .concat((c.thread || []).map(m => ({ts: m.timestamp, msg: m})))
    .map(it => ({...it, key: +parseTs(it.ts)}))
    // An item with no time goes last instead of scrambling the order.
    .sort((a, b) => (isNaN(a.key) ? Infinity : a.key) - (isNaN(b.key) ? Infinity : b.key) || 0);
  const first = c.first_name || 'Them';
  const thread = items.map(it => {
    if (it.email) {
      return '<div class="thread-email"><div class="te-head">' + icon('campaigns') +
        '<b>Email ' + escHtml(String(it.email.step)) + '</b><span>' + escHtml(it.email.subject) + '</span>' +
        '<span class="te-when">' + relTime(it.email.sent_at) + '</span></div>' +
        '<div class="te-body">' + escHtml(it.email.body) + '</div></div>';
    }
    const m = it.msg, sent = m.sender !== 'prospect';  // 'harvey' (the old name) is ours too
    return '<div class="thread-msg ' + (sent ? 'sent' : 'received') + '"><div class="sender">' +
      (sent ? 'rFlow' : escHtml(first)) + ' &middot; ' + relTime(m.timestamp) + '</div>' +
      escHtml(m.content) + '</div>';
  }).join('');
  const draft = c.draft
    ? '<div class="thread-draft"><div class="sender">' + icon('pen') + 'rFlow drafted a reply · waiting for you</div>' +
      '<div class="td-body">' + escHtml(c.draft.body) + '</div>' +
      '<button class="btn btn-primary btn-sm" onclick="goTab(\'outbox\')">Review in Outbox' + icon('arrow') + '</button></div>'
    : '';
  const handoff = handoffSummaryHtml(c.handoff);
  const operatorNotice = c.status === 'needs_human'
    ? '<div class="thread-handoff"><p><b>Primary operator:</b> ' +
      (c.primary_operator ? escHtml(c.primary_operator) : 'Not configured') +
      (c.operator_problem ? '<br><span class="text-bad">' +
        escHtml(c.operator_problem) + '</span>' : '') + '</p></div>'
    : '';
  const name = [c.first_name, c.last_name].filter(Boolean).join(' ') || c.company || 'Unknown';
  const stage = own(STAGE_LABELS, c.stage) ? '<span class="tag">' + STAGE_LABELS[c.stage] + '</span>' : '';
  return '<div class="convo-card"><div class="convo-head">' +
    '<span class="avatar">' + initials(c.first_name, c.last_name) + '</span>' +
    '<div><h3>' + escHtml(name) + '</h3><div class="sub">' +
      escHtml([c.company, c.phone, c.prospect_email].filter(Boolean).join(' · ')) + ' · ' + relTime(c.updated_at) + '</div></div>' +
    // An escalation's intent badge says the same as its status: show one.
    '<div class="tags">' +
      (c.intent && !(c.status === 'needs_human' && c.intent === 'escalate') ? badge(c.intent) : '') +
      stage + badge(c.status) + '</div></div>' +
    '<div class="thread">' + (thread || '<p class="muted" style="font-size:13px">No messages in this thread yet.</p>') +
    operatorNotice + handoff + draft + '</div>' + convoActions(c) + '</div>';
}

// Automation resumes only after the operator explicitly returns control.
function convoActions(c) {
  if (c.status === 'needs_human' && c.prospect_status === 'opted_out') {
    // A complaint or legal threat from someone who opted out: handing it
    // back wouldn't help, rFlow never answers them.
    return '<div class="convo-actions"><span class="muted">' + icon('alert') +
      'Opted out, and rFlow handed this to you. Reply from your inbox if you need to, then:</span>' +
      '<button class="btn btn-secondary btn-sm" onclick="setConvoStatus(' + jsq(c.id) + ',\'closed\')">Close</button>' +
      '<button class="btn btn-secondary btn-sm" onclick="showOptOut(' + jsq(c.prospect_id) + ',' + jsq(c.prospect_email) +
      ')">Why opted out?</button></div>';
  }
  if (c.status === 'needs_human') {
    return '<div class="convo-actions"><span class="muted">' + icon('alert') +
      'rFlow handed this to you. Reply from your inbox, then:</span>' +
      '<button class="btn btn-secondary btn-sm" onclick="setConvoStatus(' + jsq(c.id) + ',\'open\')">Resume automation</button>' +
      '<button class="btn btn-secondary btn-sm" onclick="setConvoStatus(' + jsq(c.id) + ',\'closed\')">Close</button></div>';
  }
  if (c.status === 'open') {
    return '<div class="convo-actions"><button class="btn btn-secondary btn-sm" onclick="takeOverConversation(' +
      jsq(c.id) + ')">Take over</button><button class="btn btn-ghost btn-sm" onclick="setConvoStatus(' +
      jsq(c.id) + ',\'closed\')">Close conversation</button></div>';
  }
  if (c.status === 'closed' && c.prospect_status === 'opted_out') {
    // Reopening wouldn't help: rFlow never answers someone who opted out.
    return '<div class="convo-actions"><span class="muted">' + icon('alert') + 'Opted out. rFlow won’t write to them.</span>' +
      '<button class="btn btn-secondary btn-sm" onclick="showOptOut(' + jsq(c.prospect_id) + ',' + jsq(c.prospect_email) +
      ')">Why opted out?</button></div>';
  }
  if (c.status === 'closed') {
    return '<div class="convo-actions"><button class="btn btn-ghost btn-sm" onclick="setConvoStatus(' +
      jsq(c.id) + ',\'open\')">Reopen</button></div>';
  }
  return '';
}

async function setConvoStatus(id, status) {
  const data = await api('/api/conversations/' + encodeURIComponent(id) + '/status', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({status: status}),
  });
  if (data && data.success) showToast(status === 'open' ? 'Automation resumed for this conversation.' : 'Conversation closed; automation is paused.', 'success');
  else showToast(failMsg(data, 'Could not update that conversation.'), 'error');
  loadConversations();
  loadToday();
}

async function takeOverConversation(id) {
  const data = await api('/api/conversations/' + encodeURIComponent(id) + '/takeover', {
    method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}',
  });
  if (data?.success) showToast('You have taken control; automatic replies are paused.', 'success');
  else showToast(failMsg(data, 'Could not take over this conversation.'), 'error');
  loadConversations();
  loadToday();
}

// ── R Flow Inbox ──

function setInboxFolder(folder) {
  _inboxFolder = folder;
  _inboxSelected = '';
  document.querySelectorAll('[data-inbox-folder]').forEach(button => {
    const active = button.dataset.inboxFolder === folder;
    button.classList.toggle('on', active);
    button.setAttribute('aria-pressed', String(active));
  });
  loadInbox();
}

function scheduleInboxSearch() {
  clearTimeout(_inboxSearchTimer);
  _inboxSearchTimer = setTimeout(loadInbox, 250);
}

async function loadInbox() {
  const list = document.getElementById('inbox-list');
  if (!list) return;
  const query = document.getElementById('inbox-search')?.value || '';
  const params = new URLSearchParams({
    folder: _inboxFolder, q: query,
    unread: String(document.getElementById('inbox-unread')?.checked || false),
  });
  const data = await api('/api/inbox?' + params.toString());
  if (!data) { list.innerHTML = offlineState(); return; }
  const counts = data.counts || {};
  const status = document.getElementById('inbox-sync-status');
  const latest = (data.sync_runs || [])[0];
  status.innerHTML = latest
    ? '<p class="muted">Last sync: ' + escHtml(relTime(latest.completed_at || latest.started_at)) +
      ' · ' + escHtml(latest.status) + (latest.error ? ' · ' + escHtml(latest.error) : '') + '</p>'
    : '<p class="muted">Inbox has not synced yet.</p>';
  navCount('nav-inbox', counts.unread || 0);
  list.innerHTML = (data.messages || []).length
    ? data.messages.map(inboxRow).join('')
    : '<div class="card">' + emptyState(icon('inboxes'), 'No messages',
        'Sync your connected mailbox or change the folder filter.') + '</div>';
  if (_inboxSelected) await loadInboxDetail(_inboxSelected);
}

function inboxRow(message) {
  const person = [message.first_name, message.last_name].filter(Boolean).join(' ')
    || message.from_email || 'Unknown sender';
  return '<button class="inbox-row ' + (_inboxSelected === message.id ? 'selected ' : '') +
      (!message.is_read && _inboxFolder !== 'sent' ? 'unread' : '') +
      '" onclick="openInboxMessage(' + jsq(message.id) + ')">' +
    '<span class="inbox-row-head"><b>' + escHtml(person) + '</b><small>' +
      escHtml(relTime(message.received_at)) + '</small></span>' +
    '<span class="muted">' + escHtml(message.company || message.from_email || '') + '</span>' +
    '<span class="inbox-row-subject">' + escHtml(message.subject || '(no subject)') + '</span>' +
    '<span class="inbox-row-preview">' + escHtml((message.body || '').slice(0, 130)) + '</span></button>';
}

async function openInboxMessage(id) {
  _inboxSelected = id;
  await loadInboxDetail(id);
}

async function loadInboxDetail(id) {
  const el = document.getElementById('inbox-detail');
  const message = await api('/api/inbox/' + encodeURIComponent(id));
  if (!message) { el.innerHTML = '<p class="muted">Could not load this message.</p>'; return; }
  if (message.folder !== 'sent' && !message.is_read) {
    await api('/api/inbox/' + encodeURIComponent(id) + '/state', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({is_read: true}),
    });
    message.is_read = 1;
  }
  const person = [message.first_name, message.last_name].filter(Boolean).join(' ')
    || message.from_email || 'Unknown sender';
  const analysis = message.analysis || {};
  const review = analysis.review || {};
  const analysisPanel = analysis.summary || analysis.escalation_reason || analysis.draft_reply
    || analysis.handoff_summary
    ? '<div class="inbox-analysis"><b>' +
      escHtml(analysis.generation_status === 'policy_handoff'
        ? 'Business handoff · human review' : (analysis.category || 'Claude analysis')) + '</b>' +
      (review.decision ? '<p><b>Independent review: ' + escHtml(review.decision) +
        '</b> · ' + escHtml(String(review.attempts || 0)) + ' attempt(s)</p>' : '') +
      (review.issues?.length ? '<ul>' + review.issues.map(issue =>
        '<li>' + escHtml(issue) + '</li>').join('') + '</ul>' : '') +
      (review.required_changes?.length ? '<p>Requested corrections: ' +
        escHtml(review.required_changes.join('; ')) + '</p>' : '') +
      (analysis.summary ? '<p>' + escHtml(analysis.summary) + '</p>' : '') +
      (analysis.escalation_reason ? '<p class="text-bad">' + escHtml(analysis.escalation_reason) + '</p>' : '') +
      handoffSummaryHtml(analysis.handoff_summary) +
      (analysis.source_ids?.length ? '<small>Knowledge sources: ' +
        analysis.source_ids.map(id => escHtml(id +
          (analysis.source_refs?.[id] ? ' · ' + analysis.source_refs[id] : ''))).join('<br>') +
        '</small>' : '') +
      '</div>' : '';
  const history = (message.conversation_history || []).map(item =>
    '<div class="thread-msg ' + (item.sender === 'prospect' ? 'received' : 'sent') + '">' +
    '<div class="sender">' + escHtml(item.sender === 'prospect' ? person : 'You') +
    (item.timestamp ? ' · ' + escHtml(relTime(item.timestamp)) : '') + '</div>' +
    escHtml(item.content || '') + '</div>').join('');
  const historyHtml = history
    ? '<details class="inbox-history"><summary>Conversation history</summary>' + history + '</details>'
    : '';
  const processingError = message.process_error
    ? '<div class="inbox-analysis"><b>Safety processing needs attention</b><p class="text-bad">' +
      escHtml(message.process_error) + '</p><button class="btn btn-secondary btn-sm" onclick="retryInboxSafety(' +
      jsq(id) + ')">Reset retry limit and sync again</button></div>' : '';
  const attachmentWarning = message.attachment_notice
    ? '<div class="inbox-analysis"><b>Attachments not available</b><p>' +
      escHtml(message.attachment_notice) + '</p></div>' : '';
  const canReply = message.folder !== 'sent' && !message.is_bounce;
  const archiveButton = message.folder !== 'sent'
    ? '<button class="btn btn-ghost btn-sm" onclick="archiveInboxMessage(' + jsq(id) + ')">Archive</button>'
    : '';
  const inboxStateButtons = message.folder !== 'sent'
    ? '<button class="btn btn-ghost btn-sm" onclick="setInboxMessageState(' + jsq(id) +
      ',{is_read:' + (!message.is_read) + '})">' +
      (message.is_read ? 'Mark unread' : 'Mark read') + '</button>' +
      (message.folder === 'needs_attention'
        ? '<button class="btn btn-ghost btn-sm" onclick="setInboxMessageState(' + jsq(id) +
          ',{folder:\'inbox\'})">Return to Inbox</button>'
        : '<button class="btn btn-ghost btn-sm" onclick="setInboxMessageState(' + jsq(id) +
          ',{folder:\'needs_attention\'})">Needs attention</button>')
    : '';
  el.innerHTML = '<div class="inbox-detail-head"><div><h3>' + escHtml(message.subject || '(no subject)') +
    '</h3><p class="muted">' + escHtml(person) + ' · ' + escHtml(message.from_email || '') +
    ' · ' + escHtml(message.company || 'Company not linked') +
    (message.to_email ? '<br>To: ' + escHtml(message.to_email) : '') +
    '</p><small>' +
    escHtml(message.received_at || '') + '</small></div></div>' +
    processingError + attachmentWarning + historyHtml +
    '<div class="inbox-message-body">' + escHtml(message.body || '') + '</div>' + analysisPanel +
    (canReply ? '<div class="page-actions inbox-actions">' +
      '<button class="btn btn-secondary btn-sm" onclick="analyzeInboxMessage(' + jsq(id) + ')">Claude: analyze / draft</button>' +
      inboxStateButtons + archiveButton + '</div>' +
      '<div class="form-group"><label class="form-label" for="inbox-reply-body">Your reply</label>' +
      '<textarea id="inbox-reply-body" class="form-input inbox-reply-editor" rows="10">' +
      escHtml(analysis.draft_reply || '') + '</textarea></div>' +
      '<button class="btn btn-primary btn-sm" onclick="previewInboxReply(' + jsq(id) + ')">Preview reply</button>' +
      '<div id="inbox-reply-preview" class="inbox-reply-preview"></div>'
      : (archiveButton ? '<div class="page-actions inbox-actions">' + inboxStateButtons + archiveButton + '</div>' : ''));
}

async function syncInbox() {
  const data = await api('/api/inbox/sync?safety_only=true', {method: 'POST'});
  if (data?.success) showToast('Inbox synced. No email was sent.', 'success');
  else showToast(failMsg(data, 'Inbox sync failed.'), 'error');
  await loadInbox();
}

async function retryInboxSafety(id) {
  const data = await api('/api/inbox/' + encodeURIComponent(id) + '/retry', {method: 'POST'});
  if (!data?.success) {
    showToast(failMsg(data, 'Could not reset the safety retry limit.'), 'error');
    return;
  }
  showToast('Retry limit reset. Inbox sync will retry the safety checks.', 'success');
  await syncInbox();
}

async function archiveInboxMessage(id) {
  const data = await api('/api/inbox/' + encodeURIComponent(id) + '/state', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({folder: 'archived'}),
  });
  if (data?.success) {
    showToast('Message archived.', 'success');
    _inboxSelected = '';
    document.getElementById('inbox-detail').innerHTML = '<p class="muted">Choose a message to read it.</p>';
    loadInbox();
  } else showToast(failMsg(data, 'Could not archive message.'), 'error');
}

async function setInboxMessageState(id, state) {
  const data = await api('/api/inbox/' + encodeURIComponent(id) + '/state', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(state),
  });
  if (!data?.success) {
    showToast(failMsg(data, 'Could not update the message.'), 'error');
    return;
  }
  await loadInbox();
  if (_inboxSelected === id) await loadInboxDetail(id);
}

async function analyzeInboxMessage(id) {
  const data = await api('/api/inbox/' + encodeURIComponent(id) + '/analyze', {method: 'POST'});
  if (!data?.success) {
    showToast(failMsg(data, 'Claude could not analyze this message.'), 'error');
    return;
  }
  showToast(data.analysis?.outbox_id ? 'Draft added to Outbox for review.' :
    'Message analyzed; it needs your attention.', 'success');
  await loadInboxDetail(id);
}

async function previewInboxReply(id) {
  const body = document.getElementById('inbox-reply-body')?.value || '';
  const data = await api('/api/inbox/' + encodeURIComponent(id) + '/reply/preview', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({body}),
  });
  if (!data?.success) {
    showToast(failMsg(data, 'Could not preview this reply.'), 'error');
    return;
  }
  const target = document.getElementById('inbox-reply-preview');
  if (!target) return;
  const blocked = (data.blocked_reasons || []).map(reason =>
    '<li>' + escHtml(reason) + '</li>').join('');
  target.innerHTML = '<section class="inbox-preview-card"><h4>Review before sending</h4>' +
    '<p><b>To:</b> ' + escHtml(data.to) + '</p>' +
    '<p><b>Subject:</b> ' + escHtml(data.subject) + '</p>' +
    '<pre>' + escHtml(data.body || '') + '</pre>' +
    '<details><summary>Thread headers</summary><dl>' +
    '<dt>Message-ID</dt><dd>' + escHtml(data.message_id || '') + '</dd>' +
    '<dt>In-Reply-To</dt><dd>' + escHtml(data.in_reply_to || '(missing)') + '</dd>' +
    '<dt>References</dt><dd>' + escHtml(data.references || '(missing)') + '</dd>' +
    '</dl></details>' +
    (blocked ? '<div class="inbox-preview-blocked"><b>Sending blocked</b><ul>' + blocked + '</ul></div>' : '') +
    '<button class="btn btn-primary" ' + (data.can_send ? '' : 'disabled ') +
      'onclick="sendInboxReply(' + jsq(id) + ',' + jsq(data.outbox_id) + ',' +
      jsq(data.updated_at) + ',' + jsq(data.to) + ')">Send email</button>' +
    '<small>Nothing is sent until you click Send email and confirm.</small></section>';
  target.scrollIntoView({behavior: 'smooth', block: 'nearest'});
}

async function sendInboxReply(messageId, outboxId, expectedUpdatedAt, to) {
  if (!window.confirm('Send this reply to ' + to + '?')) return;
  const data = await api('/api/outbox/' + encodeURIComponent(outboxId) + '/send', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({expected_updated_at: expectedUpdatedAt}),
  });
  if (!data?.success) {
    showToast(failMsg(data, 'The reply was not sent.'), 'error');
    return;
  }
  showToast('Reply sent.', 'success');
  await loadInboxDetail(messageId);
  await loadConversations();
}

// ── Claude controls and approved knowledge ──

async function loadOperatorCenter() {
  const [data, system, knowledge, activity, aiCost, systemStatus] = await Promise.all([
    api('/api/operator/controls'),
    api('/api/operator/status'),
    api('/api/knowledge'),
    api('/api/activity'),
    api('/api/ai/cost/status'),
    api('/api/system/status'),
  ]);
  if (!data) {
    document.getElementById('operator-controls').innerHTML = offlineState();
    return;
  }
  _operatorControls = data;
  _knowledgeEntries = knowledge?.entries || [];
  renderGlobalOperator(system, activity || [], aiCost, systemStatus);
  await loadProjectFiles();
  renderOperatorControls();
  renderKnowledge();
  const events = (activity || []).filter(item =>
    String(item.action_type || '').startsWith('claude_') ||
    String(item.action_type || '').startsWith('inbox_') ||
    item.action_type === 'escalation').slice(0, 10);
  document.getElementById('operator-controls').insertAdjacentHTML('beforeend',
    '<div class="subhead">Recent Claude and inbox decisions</div><div class="card">' +
    (events.length ? events.map(item => '<p class="operator-event"><b>' +
      escHtml(String(item.action_type).replace(/_/g, ' ')) + '</b> · ' +
      escHtml(item.agent) + ' · ' + escHtml(relTime(item.created_at)) +
      (item.details?.reason ? '<br><span class="muted">' + escHtml(item.details.reason) + '</span>' : '') +
      '</p>').join('') : '<p class="muted">No Claude or inbox decisions recorded yet.</p>') + '</div>');
}

const AUTOMATION_LABELS = {
  lead_discovery: 'Lead discovery',
  website_profiling: 'Website profiling',
  email_draft_generation: 'Email draft generation',
  outbound_email_sending: 'Outbound email sending',
  inbox_synchronization: 'Inbox synchronization',
  claude_email_analysis: 'Claude email analysis',
  claude_automatic_replies: 'Claude automatic replies',
  follow_up_automation: 'Follow-up automation',
  project_file_access: 'Claude project-file access',
};

function renderGlobalOperator(status, activity, aiCost, systemStatus) {
  const root = document.getElementById('operator-global');
  if (!root) return;
  if (!status) { root.innerHTML = offlineState(); return; }
  const paused = Boolean(status.pause_all);
  const automations = status.automations || {};
  const controls = Object.entries(AUTOMATION_LABELS).map(([key, label]) => {
    const item = automations[key] || {enabled: false, effective: false};
    return '<label class="operator-toggle"><input type="checkbox" ' +
      (item.enabled ? 'checked ' : '') +
      'onchange="setAutomation(' + jsq(key) + ',this.checked)"> ' +
      escHtml(label) + '<small class="muted"> · ' +
      escHtml(item.effective ? 'Active' : paused ? 'Paused by Pause All' : 'Off') +
      '</small></label>';
  }).join('');
  const remote = status.instantly_pause;
  const remoteNote = remote
    ? '<p class="' + (remote.failed_campaign_ids?.length ? 'text-bad' : 'muted') + '">' +
      'Instantly pause recorded: ' + (remote.paused_campaign_ids || []).length +
      ' campaign(s) paused, ' + (remote.failed_campaign_ids || []).length +
      ' failed. Campaigns are never automatically resumed; verify the remote state in Instantly.</p>'
    : '';
  const model = aiCost?.model || {};
  const modelIdentity = model.model_id_configured
    ? 'explicit model ID configured'
    : 'no explicit model ID';
  const pricingState = model.pricing_verified ? 'pricing verified' : 'pricing not verified';
  const aiMessage = aiCost
    ? '<p class="' + (aiCost.active ? 'muted' : 'text-bad') + '"><b>Paid AI: ' +
      escHtml(aiCost.state || 'unknown') + '</b> · ' + escHtml(model.provider || 'provider unknown') +
      ' · ' + escHtml(modelIdentity) + ' · ' + escHtml(pricingState) +
      (aiCost.message ? '<br>' + escHtml(aiCost.message) : '') + '</p>'
    : '<p class="text-bad">Paid AI authorization status is unavailable; do not make paid calls.</p>';
  const systemReady = systemStatus || {};
  const outbox = systemReady.outbox || {};
  const inboxSync = systemReady.inbox_sync || {};
  const sending = systemReady.sending || {};
  const handoffNotice = status.handoff_notification || {};
  const primaryOperator = status.primary_operator || {};
  const handoffStatus = handoffNotice.status === 'configured' && handoffNotice.verified
    ? 'Configured and verified'
    : 'NOT CONFIGURED';
  const outboxInfo = !systemStatus || ['error', 'not_configured'].includes(outbox.state)
    ? 'unavailable'
    : String(outbox.pending_review || 0) + ' pending review · ' +
      String(outbox.approved || 0) + ' approved · ' +
      String(outbox.sending || 0) + ' sending';
  const runtime = '<div class="subhead">Readiness</div>' +
    '<div class="operator-grid">' +
    '<div><b>Primary operator</b><br><span class="' +
      (primaryOperator.configured ? 'muted' : 'text-bad') + '">' +
      escHtml(primaryOperator.name || primaryOperator.problem || 'NOT CONFIGURED') +
      '</span></div>' +
    '<div><b>Database</b><br><span class="muted">' +
      escHtml(systemReady.database?.state || 'unknown') + '</span></div>' +
    '<div><b>Inbox sync</b><br><span class="muted">' +
      escHtml(inboxSync.last_result || inboxSync.state || 'not recorded') + '</span></div>' +
    '<div><b>Outbox</b><br><span class="muted">' +
      escHtml(outboxInfo) + '</span></div>' +
    '<div><b>Sending kill switch</b><br><span class="' +
      (sending.paused ? 'text-bad' : 'muted') + '">' +
      escHtml(sending.paused ? 'Paused' : sending.state === 'inactive' ? 'Not paused' : 'Unknown') +
      '</span></div>' +
    '<div><b>External human-handoff notice</b><br><span class="' +
      (handoffStatus === 'NOT CONFIGURED' ? 'text-bad' : 'muted') + '">' +
      escHtml(handoffStatus) +
      '</span></div></div>' +
    '<p class="muted">Conversations marked needs_human remain visible in the dashboard after restart. ' +
      'No external notification destination is configured; the dashboard is the durable handoff destination.</p>' +
    aiMessage +
    '<p class="muted">Paid AI status is informational. This panel never authorizes or starts a model call.</p>';
  const events = activity.filter(item =>
    String(item.action_type || '').startsWith('operator_') ||
    String(item.action_type || '').startsWith('project_file_')).slice(0, 8);
  root.innerHTML = '<div class="card"><div class="section-head"><div><h3>Global controls</h3>' +
    '<p class="' + (paused ? 'text-bad' : 'muted') + '">' +
    escHtml(paused ? 'PAUSE ALL is active. New automatic acquisition, drafts, replies, follow-ups, and sends are held.' :
      'System automation is active according to each permission below.') +
    '</p></div><div class="page-actions">' +
    (paused
      ? '<button class="btn btn-primary" onclick="setGlobalPause(false)">Resume local automations</button>'
      : '<button class="btn btn-danger" onclick="setGlobalPause(true)">Pause All</button>') +
    '</div></div>' + remoteNote +
    '<div class="operator-grid">' + controls + '</div>' +
    '<p class="muted">Pause All persists across restarts. It does not erase drafts or history, and inbound unsubscribe/suppression checks remain active. Remote Instantly campaigns may require manual verification.</p>' +
    runtime +
    '<div class="subhead">Operator activity</div>' +
    (events.length ? events.map(item => '<p class="operator-event"><b>' +
      escHtml(String(item.action_type).replace(/_/g, ' ')) + '</b> · ' +
      escHtml(item.agent) + ' · ' + escHtml(relTime(item.created_at)) +
      (item.details?.reason ? '<br><span class="muted">' + escHtml(item.details.reason) + '</span>' : '') +
      '</p>').join('') : '<p class="muted">No operator-control or project-file events yet.</p>') +
    '</div>';
}

async function setGlobalPause(paused) {
  const data = await api('/api/operator/automations', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({action: paused ? 'pause_all' : 'resume'}),
  });
  showToast(data?.success ? (paused ? 'Pause All is active.' : data.message || 'Local automations resumed.')
    : failMsg(data, data?.local_paused ? 'Local Pause All is active; remote status needs attention.' :
      'Could not change global pause.'), data?.success ? 'success' : 'error');
  await loadOperatorCenter();
}

async function setAutomation(name, enabled) {
  const data = await api('/api/operator/automations', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({name, enabled}),
  });
  if (!data?.success) showToast(failMsg(data, 'Could not change automation permission.'), 'error');
  await loadOperatorCenter();
}

async function loadProjectFiles() {
  const root = document.getElementById('project-file-access');
  if (!root) return;
  const data = await api('/api/project-files');
  if (!data) { root.innerHTML = offlineState(); return; }
  const sources = data.sources || [];
  const counts = sources.reduce((result, item) => {
    result[item.status] = (result[item.status] || 0) + 1;
    return result;
  }, {});
  root.innerHTML = '<div class="card"><div class="section-head"><div><h3>Project files · read only</h3>' +
    '<p class="muted">Only allowlisted text under the project root is indexed. Hidden, credential-like, database, build, and dependency files are excluded.</p>' +
    '<p class="muted">' + sources.length + ' indexed records · ' +
    Object.entries(counts).map(([key, value]) => escHtml(key + ': ' + value)).join(' · ') +
    '</p></div><button class="btn btn-secondary" onclick="indexProjectFiles()">Refresh index</button></div>' +
    '<div class="form-row"><div class="form-group"><label class="form-label" for="project-search">Search indexed files</label>' +
    '<input id="project-search" class="form-input" maxlength="200" placeholder="Search project text"></div>' +
    '<button class="btn btn-secondary" onclick="searchProjectFiles()">Search</button></div>' +
    '<div class="form-group"><label class="form-label" for="project-question">Ask about the project</label>' +
    '<textarea id="project-question" class="form-input" rows="2" maxlength="500" placeholder="Summarize how a workflow works"></textarea></div>' +
    '<button class="btn btn-secondary" onclick="summarizeProjectFiles()">Summarize with citations</button>' +
    '<div id="project-file-results"></div></div>';
}

async function indexProjectFiles() {
  const data = await api('/api/project-files/index', {method: 'POST'});
  showToast(data?.success
    ? 'Index refreshed: ' + data.indexed + ' indexed, ' + data.skipped + ' skipped, ' + data.errors + ' errors.'
    : failMsg(data, 'Project file indexing failed.'), data?.success ? 'success' : 'error');
  await loadProjectFiles();
}

async function searchProjectFiles() {
  const query = document.getElementById('project-search')?.value || '';
  const data = await api('/api/project-files/search?q=' + encodeURIComponent(query));
  if (!data?.results) {
    showToast(failMsg(data, 'Project file search failed.'), 'error');
    return;
  }
  renderProjectFileResults(data.results);
}

async function summarizeProjectFiles() {
  const question = document.getElementById('project-question')?.value || '';
  const data = await api('/api/project-files/summarize', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({question}),
  });
  const root = document.getElementById('project-file-results');
  if (!data?.success) {
    showToast(failMsg(data, 'Project summary failed.'), 'error');
    return;
  }
  root.innerHTML = '<div class="inbox-analysis"><b>Project summary</b><p>' +
    escHtml(data.summary || data.message || '') + '</p>' +
    (data.sources || []).map(source => '<small>' + escHtml(source.path + ':' +
      (source.lines || []).join(', ')) + '</small>').join('<br>') + '</div>';
}

function renderProjectFileResults(results) {
  const root = document.getElementById('project-file-results');
  root.innerHTML = results.length ? results.map(result =>
    '<article class="operator-event"><b>' + escHtml(result.path) + '</b> ' +
    '<button class="btn btn-ghost btn-sm" onclick="readProjectFile(' + jsq(result.path) + ')">Read indexed file</button>' +
    result.excerpts.map(excerpt => '<p><small>Line ' + excerpt.line + '</small><br>' +
      escHtml(excerpt.text) + '</p>').join('') + '</article>').join('')
    : '<p class="muted">No matching indexed files.</p>';
}

async function readProjectFile(path) {
  const data = await api('/api/project-files/read?path=' + encodeURIComponent(path));
  const root = document.getElementById('project-file-results');
  if (!data?.content) {
    showToast(failMsg(data, 'Could not read the indexed file.'), 'error');
    return;
  }
  root.insertAdjacentHTML('beforeend', '<details open><summary>' + escHtml(data.path) +
    ' · ' + data.size + ' bytes</summary><pre class="project-file-content">' +
    escHtml(data.content) + '</pre></details>');
}

function renderOperatorControls() {
  const root = document.getElementById('operator-controls');
  const opts = _operatorControls.controls;
  const categories = _operatorControls.categories || [];
  const approvals = new Set(opts.approval_categories || []);
  const allowed = new Set(opts.allowed_categories || []);
  const checks = (list, selected, key, lockSet) => list.map(category =>
    '<label class="operator-category"><input type="checkbox" data-category-group="' + key +
    '" value="' + escHtml(category) + '" ' + (selected.has(category) ? 'checked ' : '') +
    (lockSet?.includes(category) ? 'disabled ' : '') + 'onchange="saveOperatorCategories(\'' + key + '\')"> ' +
    escHtml(category.replace(/_/g, ' ')) + '</label>').join('');
  const replyMode = _operatorControls.reply_autonomy || {mode: 'manual_review'};
  const modeNames = {
    manual_review: 'MANUAL REVIEW',
    first_five: 'FIRST FIVE',
    guarded_automation: 'GUARDED AUTOMATION',
  };
  const reviews = replyMode.recent_reviews || [];
  const reviewRows = reviews.map(item =>
    '<p class="operator-event"><b>' + escHtml(item.decision) + '</b> · ' +
    escHtml(item.category.replace(/_/g, ' ')) + ' · ' +
    escHtml(item.subject || item.message_id) +
    (item.reasoning_summary ? '<br><span class="muted">' +
      escHtml(item.reasoning_summary) + '</span>' : '') +
    (item.issues?.length ? '<br><span class="text-bad">' +
      escHtml(item.issues.join('; ')) + '</span>' : '') +
    '<br><button class="btn btn-ghost btn-sm" onclick="openReviewedInboxMessage(' +
      jsq(item.message_id) + ')">Open in Inbox</button></p>'
  ).join('');
  const modePanel = '<div class="card"><div class="section-head"><div><h3>Reply autonomy</h3>' +
    '<p><b>' + escHtml(modeNames[replyMode.mode] || 'MANUAL REVIEW') + '</b></p>' +
    (replyMode.mode === 'first_five'
      ? '<p class="muted">Successful operator-approved pilot replies: ' +
        escHtml(String(replyMode.pilot_sent || 0)) + ' / 5. Only confirmed successful sends count.</p>' : '') +
    (replyMode.pilot_message
      ? '<p class="text-bad">' + escHtml(replyMode.pilot_message) + '</p>' : '') +
    '<p class="muted">The second review is a separate model call. Errors, invalid output, and non-PASS results never qualify for automatic sending.</p>' +
    '</div></div><div class="page-actions">' +
    '<button class="btn btn-secondary" onclick="setReplyMode(\'manual_review\')">Manual Review</button>' +
    '<button class="btn btn-secondary" onclick="setReplyMode(\'first_five\')">Start First Five Pilot</button>' +
    (replyMode.mode === 'first_five'
      ? '<button class="btn btn-secondary" onclick="resetReplyPilot()">Reset Pilot Counter</button>' : '') +
    (replyMode.mode === 'guarded_automation'
      ? '<button class="btn btn-danger" onclick="setReplyMode(\'manual_review\')">Disable Guarded Automation</button>'
      : '<button class="btn btn-danger" onclick="setReplyMode(\'guarded_automation\')">Enable Guarded Automation</button>') +
    '</div><div class="subhead">Recent independent reviews</div>' +
    (reviewRows || '<p class="muted">No reviewed replies yet.</p>') + '</div>';
  root.innerHTML = modePanel + '<div class="card"><div class="operator-grid">' +
    '<label class="operator-toggle"><input type="checkbox" ' + (opts.inbox_sync_enabled ? 'checked ' : '') +
      'onchange="saveOperatorToggle(\'inbox_sync_enabled\',this.checked)"> Sync inbox (safety checks remain active)</label>' +
    '<label class="operator-toggle"><input type="checkbox" ' + (opts.auto_processing_enabled ? 'checked ' : '') +
      'onchange="saveOperatorToggle(\'auto_processing_enabled\',this.checked)"> Allow Claude to classify and prepare replies</label>' +
    '<label class="operator-toggle"><input type="checkbox" ' + (opts.auto_reply_enabled ? 'checked ' : '') +
      'onchange="saveOperatorToggle(\'auto_reply_enabled\',this.checked)"> Allow eligible replies to send automatically</label></div>' +
    '<p class="muted">Automatic replies also require Automatic Sending mode, approved knowledge, an eligible category, provider support, and every existing send/compliance gate. Sensitive categories always need a human. Initial cold outreach and follow-ups are separate permissions.</p>' +
    '<h3>Categories Claude may handle automatically</h3><div class="operator-categories">' +
      checks(categories, allowed, 'allowed_categories') + '</div>' +
    '<h3>Categories that always wait for your review</h3><div class="operator-categories">' +
      checks(categories, approvals, 'approval_categories', _operatorControls.always_requires_human) + '</div>' +
    '<div class="form-row"><div class="form-group"><label class="form-label" for="operator-tone">Tone</label>' +
      '<input id="operator-tone" class="form-input" maxlength="160" value="' + escHtml(opts.tone) + '"></div>' +
      '<div class="form-group"><label class="form-label" for="operator-language">Reply language</label>' +
      '<select id="operator-language" class="form-input">' + ['auto','en','cs','fr'].map(lang =>
        '<option value="' + lang + '" ' + (opts.language === lang ? 'selected' : '') + '>' + lang + '</option>').join('') +
      '</select></div><div class="form-group"><label class="form-label" for="operator-max">Daily auto-reply cap</label>' +
      '<input id="operator-max" class="form-input" type="number" min="0" max="100" value="' +
      escHtml(opts.max_auto_replies_per_day) + '"></div>' +
      '<div class="form-group"><label class="form-label" for="operator-max-interactions">Max automatic replies per conversation</label>' +
      '<input id="operator-max-interactions" class="form-input" type="number" min="1" max="10" value="' +
      escHtml(opts.max_auto_interactions_per_conversation) + '"></div>' +
      '<div class="form-group"><label class="form-label" for="operator-confidence">Minimum generation and review confidence</label>' +
      '<input id="operator-confidence" class="form-input" type="number" min="0.85" max="1" step="0.01" value="' +
      escHtml(opts.min_auto_reply_confidence) + '"></div></div>' +
    '<h3>Approved receipt acknowledgements</h3><div class="form-row">' +
      ['en','cs','fr'].map(lang => '<div class="form-group"><label class="form-label" for="operator-ack-' + lang + '">' +
        lang.toUpperCase() + '</label><textarea id="operator-ack-' + lang +
        '" class="form-input" rows="2" maxlength="500">' +
        escHtml(opts.acknowledgement_templates?.[lang] || '') +
        '</textarea></div>').join('') + '</div>' +
    '<div class="form-group"><label class="form-label" for="operator-rules">Additional guidance (cannot override safety rules)</label>' +
      '<textarea id="operator-rules" class="form-input" rows="3" maxlength="3000">' +
      escHtml(opts.additional_rules) + '</textarea></div>' +
    '<button class="btn btn-primary btn-sm" onclick="saveOperatorTextSettings()">Save Claude settings</button>' +
    '<div class="subhead">Permissions</div><p class="muted">Read inbox and approved knowledge; classify and draft only when enabled. Cannot edit safety rules or global send limits, read credentials, or bypass the Outbox and delivery gates.</p></div>';
}

async function setReplyMode(mode) {
  let confirmation = '';
  if (mode === 'guarded_automation') {
    confirmation = window.prompt('Type GUARDED AUTOMATION to explicitly enable this mode:') || '';
    if (confirmation !== 'GUARDED AUTOMATION') return;
  }
  const data = await api('/api/operator/reply-mode', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({mode, confirmation}),
  });
  if (!data?.success) showToast(failMsg(data, 'Could not change reply autonomy.'), 'error');
  else showToast('Reply mode: ' + mode.replace(/_/g, ' '), 'success');
  await loadOperatorCenter();
}

async function resetReplyPilot() {
  const confirmation = window.prompt('Type RESET PILOT to reset the First Five counter:') || '';
  if (confirmation !== 'RESET PILOT') return;
  const data = await api('/api/operator/reply-mode', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({action: 'reset_pilot', confirmation}),
  });
  if (!data?.success) showToast(failMsg(data, 'Could not reset the pilot counter.'), 'error');
  else showToast('Pilot counter reset and recorded.', 'success');
  await loadOperatorCenter();
}

async function openReviewedInboxMessage(id) {
  goTab('inbox');
  _inboxFolder = 'needs_attention';
  await loadInbox();
  await openInboxMessage(id);
}

async function saveOperatorToggle(key, value) {
  const data = await api('/api/operator/controls', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({[key]: value}),
  });
  if (!data?.success) showToast(failMsg(data, 'Could not update Claude controls.'), 'error');
  await loadOperatorCenter();
}

async function saveOperatorCategories(key) {
  const selected = [...document.querySelectorAll('[data-category-group="' + key + '"]:checked')]
    .map(input => input.value);
  const data = await api('/api/operator/controls', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({[key]: selected}),
  });
  if (!data?.success) showToast(failMsg(data, 'Could not update category controls.'), 'error');
  await loadOperatorCenter();
}

async function saveOperatorTextSettings() {
  const data = await api('/api/operator/controls', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({
      tone: document.getElementById('operator-tone').value,
      language: document.getElementById('operator-language').value,
      max_auto_replies_per_day: Number(document.getElementById('operator-max').value),
      max_auto_interactions_per_conversation:
        Number(document.getElementById('operator-max-interactions').value),
      min_auto_reply_confidence:
        Number(document.getElementById('operator-confidence').value),
      acknowledgement_templates: Object.fromEntries(['en','cs','fr'].map(lang =>
        [lang, document.getElementById('operator-ack-' + lang).value])),
      additional_rules: document.getElementById('operator-rules').value,
    }),
  });
  showToast(data?.success ? 'Claude settings saved.' : failMsg(data, 'Could not save Claude settings.'),
    data?.success ? 'success' : 'error');
  await loadOperatorCenter();
}

function renderKnowledge() {
  const root = document.getElementById('knowledge-list');
  if (!_knowledgeEntries.length) {
    root.innerHTML = '<div class="card"><p class="muted">No knowledge entries yet. Add verified company facts and approve them before Claude can use them.</p></div>';
    return;
  }
  const groups = [
    ['pending', 'Pending review'],
    ['approved', 'Approved'],
    ['rejected', 'Rejected'],
    ['needs_revision', 'Needs revision'],
  ];
  root.innerHTML = groups.map(([status, label]) => {
    const entries = _knowledgeEntries.filter(entry =>
      (entry.review_status || 'pending') === status);
    if (!entries.length) return '';
    return '<div class="subhead">' + label + ' (' + entries.length + ')</div>' +
      entries.map(entry => {
        const history = (entry.review_history || []).map(event =>
          '<div class="knowledge-history-entry"><b>' + escHtml(event.decision.replace(/_/g, ' ')) +
          '</b> · ' + escHtml(event.reviewed_by) + ' · ' + escHtml(event.reviewed_at) +
          (event.note ? '<p>' + escHtml(event.note) + '</p>' : '') +
          '<small class="muted">Content SHA-256: ' + escHtml(event.content_sha256) +
          ' · Source SHA-256: ' + escHtml(event.source_sha256 || 'not recorded') +
          ' · ' + escHtml(event.verification_status) + '</small>' +
          '<pre class="knowledge-preview">' + escHtml(event.content) + '</pre></div>'
        ).join('');
        const statusBadge = status === 'approved' && !entry.source_current
          ? '<span class="badge t-bad">Approved record · stale source; excluded from AI</span>'
          : status === 'approved' ? '<span class="badge t-good">Approved</span>'
          : status === 'rejected' ? '<span class="badge t-bad">Rejected</span>'
            : status === 'needs_revision'
              ? '<span class="badge t-waiting">Needs revision</span>'
              : '<span class="badge t-waiting">Pending review</span>';
        return '<article class="card knowledge-card"><div><h3>' + escHtml(entry.title) +
          '</h3><span class="tag">' + escHtml(entry.category) + '</span> ' + statusBadge +
          '<p class="muted">Verification: ' + escHtml(entry.verification_status || 'unverified') +
          ' · Source: ' + escHtml(entry.source_current ? 'current' : 'missing or changed') +
          '</p><p><b>Source reference:</b> ' + escHtml(entry.source_ref || 'none') + '</p>' +
          '<small class="muted">' + [
            entry.source_path ? 'Path: ' + entry.source_path : '',
            entry.source_section ? 'Section: ' + entry.source_section : '',
            entry.source_sha256 ? 'Source SHA-256: ' + entry.source_sha256 : '',
            entry.content_sha256 ? 'Content SHA-256: ' + entry.content_sha256 : '',
            entry.ingested_at ? 'Ingested: ' + entry.ingested_at : '',
          ].filter(Boolean).map(escHtml).join(' · ') + '</small>' +
          '<p class="knowledge-preview">' + escHtml(entry.content) + '</p>' +
          (entry.reviewed_at ? '<small class="muted">Latest decision ' +
            escHtml(entry.reviewed_at) + ' by ' + escHtml(entry.reviewed_by || 'operator') +
            '</small>' : '') +
          (history ? '<details class="knowledge-history"><summary>Version and review history (' +
            entry.review_history.length + ')</summary>' + history + '</details>' : '') +
          '</div><div class="page-actions">' +
          '<button class="btn btn-secondary btn-sm" onclick="editKnowledge(' +
            jsq(entry.id) + ')">Edit</button>' +
          '<button class="btn btn-primary btn-sm" onclick="reviewKnowledge(' +
            jsq(entry.id) + ', \'approve\')" ' +
            (entry.source_current ? '' : 'disabled title="The source changed or is unavailable."') +
            '>Approve</button>' +
          '<button class="btn btn-secondary btn-sm" onclick="reviewKnowledge(' +
            jsq(entry.id) + ', \'reject\')">Reject</button>' +
          '<button class="btn btn-secondary btn-sm" onclick="reviewKnowledge(' +
            jsq(entry.id) + ', \'needs_revision\')">Needs revision</button>' +
          '<button class="btn btn-secondary btn-sm" onclick="reviewKnowledge(' +
            jsq(entry.id) + ', \'keep_pending\')">Keep pending</button>' +
          '<button class="btn btn-ghost btn-sm" onclick="deleteKnowledge(' +
            jsq(entry.id) + ')">Delete</button></div></article>';
      }).join('');
  }).join('') || '<div class="card"><p class="muted">No knowledge entries yet.</p></div>';
}

async function previewKnowledgeImport() {
  const root = document.getElementById('knowledge-import-preview');
  root.innerHTML = '<p class="muted">Reading allowlisted local knowledge source…</p>';
  const data = await api('/api/knowledge/import-preview');
  if (!data?.candidates) {
    root.innerHTML = '<p class="text-bad">' +
      escHtml(failMsg(data, 'Could not preview local knowledge sources.')) + '</p>';
    return;
  }
  _knowledgePreview = data;
  renderKnowledgeImport();
}

function renderKnowledgeImport() {
  const root = document.getElementById('knowledge-import-preview');
  const preview = _knowledgePreview;
  if (!root || !preview) return;
  const sources = (preview.sources || []).map(source =>
    '<p><b>' + escHtml(source.path) + '</b> · ' + escHtml(source.status) +
    ' · ' + (source.present ? 'present' : 'missing') +
    (source.reason ? '<br><span class="muted">' + escHtml(source.reason) + '</span>' : '') +
    '</p>').join('');
  const candidates = (preview.candidates || []).map(candidate =>
    '<article class="operator-event">' +
    (candidate.stageable
      ? '<label><input type="checkbox" class="knowledge-candidate" value="' +
        escHtml(candidate.candidate_id) + '"> Select</label> ' : '<span class="badge t-bad">Excluded</span> ') +
    '<b>' + escHtml(candidate.title) + '</b> · ' + escHtml(candidate.category) +
    '<p>' + escHtml(candidate.content || candidate.excluded_reason) + '</p>' +
    '<small class="muted">' + escHtml(candidate.source_ref) +
      ' · Section: ' + escHtml(candidate.source_section) +
      ' · SHA-256: ' + escHtml(candidate.source_sha256) +
      ' · Previewed: ' + escHtml(preview.generated_at) +
      ' · ' + escHtml(candidate.verification_status) + '</small></article>'
  ).join('');
  root.innerHTML = '<div class="inbox-analysis"><b>Source audit</b>' + sources +
    (preview.missing_business_information?.length
      ? '<p><b>Business details still requiring confirmation:</b> ' +
        escHtml(preview.missing_business_information.join('; ')) + '</p>' : '') +
    '<p class="muted">Every staged item remains unverified and pending. Approval requires a separate human review.</p>' +
    '</div>' + (candidates || '<p class="muted">No candidate excerpts were found.</p>') +
    (preview.candidates?.some(candidate => candidate.stageable)
      ? '<button class="btn btn-primary btn-sm" onclick="stageKnowledgeImport()">Stage selected candidates</button>' : '');
}

async function stageKnowledgeImport() {
  const candidate_ids = [...document.querySelectorAll('.knowledge-candidate:checked')]
    .map(input => input.value);
  if (!candidate_ids.length) {
    showToast('Select at least one candidate to stage.', 'error');
    return;
  }
  const data = await api('/api/knowledge/import', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({candidate_ids}),
  });
  if (!data?.success) {
    showToast(failMsg(data, 'Could not stage knowledge candidates.'), 'error');
    return;
  }
  showToast(data.staged + ' staged; ' + data.already_present + ' already present. None approved.',
    'success');
  await loadOperatorCenter();
  renderKnowledgeImport();
}

function editKnowledge(id) {
  const entry = _knowledgeEntries.find(item => item.id === id);
  if (!entry) return;
  document.getElementById('knowledge-id').value = entry.id;
  document.getElementById('knowledge-title').value = entry.title;
  document.getElementById('knowledge-category').value = entry.category;
  document.getElementById('knowledge-content').value = entry.content;
  document.getElementById('knowledge-source-ref').value = entry.source_ref || '';
  document.getElementById('knowledge-form-title').textContent = 'Edit knowledge (approval will reset)';
  document.getElementById('knowledge-title').focus();
}

function resetKnowledgeForm() {
  ['knowledge-id','knowledge-title','knowledge-content','knowledge-source-ref'].forEach(
    id => document.getElementById(id).value = '');
  document.getElementById('knowledge-category').value = 'general';
  document.getElementById('knowledge-form-title').textContent = 'Add knowledge';
}

async function saveKnowledge() {
  const data = await api('/api/knowledge', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({
      id: document.getElementById('knowledge-id').value,
      title: document.getElementById('knowledge-title').value,
      category: document.getElementById('knowledge-category').value,
      content: document.getElementById('knowledge-content').value,
      source_ref: document.getElementById('knowledge-source-ref').value,
    }),
  });
  if (!data?.success) {
    showToast(failMsg(data, 'Could not save knowledge.'), 'error');
    return;
  }
  showToast('Saved as unapproved. Approve it when you have checked the facts.', 'success');
  resetKnowledgeForm();
  loadOperatorCenter();
}

async function reviewKnowledge(id, decision) {
  const reviewer = (window.prompt('Your name (recorded with this review):') || '').trim();
  if (!reviewer) return;
  let verified = false;
  if (decision === 'approve') {
    verified = confirm('I checked this exact content against its cited source and verified every claim. Approve it for customer-facing AI use?');
    if (!verified) return;
  }
  const needsNote = decision === 'reject' || decision === 'needs_revision';
  const note = window.prompt(
    needsNote ? 'Record the reason for this decision:' : 'Optional review note:',
    '',
  );
  if (note === null || (needsNote && !note.trim())) return;
  const data = await api('/api/knowledge/' + encodeURIComponent(id) + '/review', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({decision, reviewed_by: reviewer, verified, note}),
  });
  const labels = {
    approve: 'approved', reject: 'rejected', needs_revision: 'returned for revision',
    keep_pending: 'kept pending',
  };
  showToast(data?.success ? 'Knowledge ' + labels[decision] + '.' :
    failMsg(data, 'Could not record this review.'), data?.success ? 'success' : 'error');
  loadOperatorCenter();
}

async function deleteKnowledge(id) {
  if (!confirm('Delete this knowledge entry?')) return;
  const data = await api('/api/knowledge/' + encodeURIComponent(id), {method: 'DELETE'});
  showToast(data?.success ? 'Knowledge deleted.' : 'Could not delete this entry.',
    data?.success ? 'success' : 'error');
  loadOperatorCenter();
}

// ── Inboxes: the main mailbox and the extra ones you connected ──

const INBOX_STATE = {
  sending: ['Odesílá', 't-good'],
  paused: ['Pozastavená', 't-waiting'],
  not_connected: ['Nepřipojená', 't-bad'],
};
const INBOX_KINDS = {
  gmail: ['Gmail', 'Google Workspace nebo Gmail. Přihlaste se v prohlížeči přes Google.'],
  microsoft: ['Microsoft 365', 'Outlook nebo Microsoft 365. Přihlaste se v prohlížeči přes Microsoft.'],
  smtp: ['Jiný (SMTP)', 'Libovolný jiný e-mailový server, přes jeho SMTP a heslo.'],
};
let _inboxes = null;
let _inboxPoll = null;

function inboxBadge(ib) {
  const [label, tone] = INBOX_STATE[ib.state] || [ib.state, 't-idle'];
  return '<span class="badge ' + tone + '">' + escHtml(label) + '</span>';
}

function inboxMeter(ib) {
  const cap = Math.max(1, Number(ib.cold_cap) || 0);
  const sent = Number(ib.cold_sent_today) || 0;
  const pct = Math.min(100, Math.round(sent / cap * 100));
  return '<div class="inbox-meter"><div class="line"><span>Dnes odesláno</span><span>' +
    sent + ' / ' + Number(ib.cold_cap) + '</span></div>' +
    '<div class="progress-bar"><div class="progress-fill ' + (pct >= 100 ? 'yellow' : 'green') +
    '" style="width:' + pct + '%"></div></div></div>';
}

function inboxDate(iso) {
  if (!iso) return '';
  const d = new Date(iso.length === 10 ? iso + 'T00:00:00' : iso);
  return isNaN(d) ? iso : d.toLocaleDateString(undefined, {month: 'short', day: 'numeric', year: 'numeric'});
}

async function loadInboxes() {
  const el = document.getElementById('inboxes-list');
  const actions = document.getElementById('inboxes-actions');
  const data = await api('/api/inboxes');
  if (!data) { el.innerHTML = offlineState(); return; }
  _inboxes = data;
  if (!data.native) {
    actions.innerHTML = '';
    el.innerHTML = emptyState(icon('inboxes'), 'Odesílá za vás Instantly',
      'Vlastní schránky (Gmail, Microsoft 365 nebo SMTP) jdou používat, když v rflow.yaml ' +
      'nastavíte channels.email.provider na jednoho z nich.');
    return;
  }
  actions.innerHTML = '<button class="btn btn-primary" onclick="openAddInbox()">' + icon('plus') +
    'Přidat schránku</button>';

  let html = '';
  if (data.sending_paused) {
    html += '<div class="notice wait"><b>Veškeré odesílání je pozastavené:</b> ' + escHtml(data.sending_paused) +
      '. Obnovit jej můžete v Přehledu.</div>';
  }
  const list = data.inboxes || [];
  const sending = list.filter(i => i.state === 'sending');
  const capToday = sending.reduce((n, i) => n + (Number(i.cold_cap) || 0), 0);
  const sentToday = list.reduce((n, i) => n + (Number(i.cold_sent_today) || 0), 0);
  const waiting = list.reduce((n, i) => n + (Number(i.first_emails_waiting) || 0), 0);
  html += '<div class="inbox-summary">' +
    '<span><b>' + list.length + '</b> ' + rfInboxPlural(list.length) + ', <b>' + sending.length + '</b> odesílá</span>' +
    '<span><b>' + sentToday + '</b>' + (capToday ? ' z <b>' + Math.min(capToday, Number(data.max_daily_sends)) + '</b>' : '') + ' e-mailů dnes</span>' +
    '<span><b>' + waiting + '</b> prvních e-mailů čeká</span></div>';

  html += '<div class="inbox-list">';
  list.forEach((ib, i) => {
    const letter = (ib.address || '?').charAt(0).toUpperCase();
    const sub = [ib.name, ib.main ? 'Hlavní schránka' : (INBOX_KINDS[ib.provider === 'google' ? 'gmail' : ib.provider] || [ib.provider])[0]]
      .filter(Boolean).join(' · ');
    html += '<button class="inbox-row" onclick="openInbox(' + i + ')" aria-label="Otevřít ' + escHtml(ib.address || 'hlavní schránku') + '">' +
      '<span class="inbox-avatar" aria-hidden="true">' + escHtml(letter) + '</span>' +
      '<span class="inbox-who"><div class="addr">' + escHtml(ib.address || '(hlavní schránka)') + '</div>' +
      '<div class="sub">' + escHtml(sub) + '</div></span>' +
      inboxBadge(ib) + inboxMeter(ib) +
      '<span class="inbox-waiting"><b>' + Number(ib.first_emails_waiting) + '</b>čeká</span>' +
      icon('chevron', 'chev') + '</button>';
  });
  html += '</div>';

  if (!data.several) {
    html += '<div class="card"><div class="card-title">Proč přidat další schránku?</div><div class="inbox-help">' +
      '<div class="inset"><h4>Více e-mailů denně</h4><p>Každá schránka odešle až ' + Number(data.per_inbox_daily_cap) +
      ' e-mailů denně. Dvě schránky znamenají dvojnásobek, stále pod vaším denním stropem ' + Number(data.max_daily_sends) + '.</p></div>' +
      '<div class="inset"><h4>Ochrana hlavní adresy</h4><p>Odesílejte z druhé domény, aby se špatný týden nikdy nedotkl vaší běžné pošty.</p></div>' +
      '<div class="inset"><h4>Výběr podle kampaně</h4><p>Určete, ze kterých schránek která kampaň odesílá. Odpovědi se vždy vracejí do schránky, která vlákno začala.</p></div>' +
      '</div><div class="btn-group"><button class="btn btn-secondary" onclick="openAddInbox()">' + icon('plus') + 'Přidat schránku</button></div></div>';
  }
  el.innerHTML = html;
}

// The dialog: one inbox's detail, or adding one.

function inboxDialog(html) {
  const d = document.getElementById('inbox-dialog');
  d.innerHTML = html;
  if (!d.open) d.showModal();
  return d;
}

function closeInboxDialog() {
  if (_inboxPoll) { clearInterval(_inboxPoll); _inboxPoll = null; }
  const d = document.getElementById('inbox-dialog');
  if (d.open) d.close();
}

function inboxDialogHead(title, sub, extra) {
  return '<div class="modal-head"><div><h3 id="inbox-dialog-title">' + title + '</h3>' +
    (sub ? '<div class="sub">' + sub + '</div>' : '') + '</div>' + (extra || '') +
    '<button class="btn btn-ghost btn-sm btn-icon" onclick="closeInboxDialog()" aria-label="Close">' + icon('close') + '</button></div>';
}

function openInbox(i) {
  const ib = (_inboxes && _inboxes.inboxes || [])[i];
  if (!ib) return;
  const campaigns = (_inboxes.campaigns || []);
  const pools = _inboxes.pools || {};
  const using = campaigns.filter(c => (pools[c.id] || []).includes(ib.id));
  const everyInbox = campaigns.filter(c => !pools[c.id]);
  let body = '';
  if (ib.state === 'not_connected') {
    body += '<div class="notice bad"><b>Nepřipojená.</b> ' +
      escHtml(ib.connect_hint || 'rFlow se z tohoto počítače nedokáže přihlásit. Zkontrolujte připojení, nebo schránku odeberte a přidejte znovu.') + '</div>';
  }
  if (ib.paused_reason) {
    body += '<div class="notice wait"><b>Pozastavená:</b> ' + escHtml(ib.paused_reason) + '</div>';
  }
  body += '<div class="modal-stats">' +
    '<div class="inset"><div class="k">Dnes odesláno</div><div class="v">' + Number(ib.cold_sent_today) + ' / ' + Number(ib.cold_cap) + '</div></div>' +
    '<div class="inset"><div class="k">Prvních e-mailů čeká</div><div class="v">' + Number(ib.first_emails_waiting) + '</div></div>' +
    '<div class="inset"><div class="k">Zahřívání od</div><div class="v">' + (ib.warmup_started_at ? escHtml(inboxDate(ib.warmup_started_at)) : '<span class="muted">Zavedená</span>') + '</div></div>' +
    '</div>';
  body += '<div class="modal-section"><h4>Kampaně, které z ní odesílají</h4>';
  if (!campaigns.length) body += '<p>Zatím žádné kampaně.</p>';
  else {
    const names = using.concat(everyInbox).map(c => escHtml(c.name || 'Bez názvu'));
    const shown = names.slice(0, 6).join(', ') + (names.length > 6 ? ' a další ' + (names.length - 6) : '');
    body += names.length ? '<p>' + shown + '</p>' : '<p>Žádná. Všechny kampaně si vybraly jiné schránky.</p>';
    if (everyInbox.length) body += '<p class="form-hint">Kampaně, které si schránky nevybraly, odesílají ze všech.</p>';
  }
  body += '</div>';

  if (ib.main) {
    const kind = ib.provider === 'gmail' || ib.provider === 'microsoft' ? ib.provider : '';
    if (ib.state === 'not_connected' && kind) {
      const can = (_inboxes.can_connect || {})[kind];
      body = '<div id="main-status"></div>' + (can
        ? '<div class="notice bad"><b>Nepřipojená.</b> Přihlaste se ke schránce, ze které rFlow odesílá.</div>' +
          '<button class="btn btn-primary" id="main-go" onclick="connectMainMailbox(\'' + kind + '\')">Přihlásit se přes ' +
          (kind === 'gmail' ? 'Google' : 'Microsoft') + '</button><div style="height:16px"></div>'
        : connectSetupNotice(kind)) + body.replace(/<div class="notice bad"><b>Nepřipojená.<\/b>[\s\S]*?<\/div>/, '');
    }
    body += '<div class="modal-section"><h4>Nastavení</h4><p>Hlavní schránka se nastavuje v rflow.yaml: ' +
      'adresa je persona.email, denní strop channels.email.per_inbox_daily_cap a pozastavení vypne ' +
      'veškeré odesílání.</p></div>';
    inboxDialog(inboxDialogHead(escHtml(ib.address || 'Hlavní schránka'), inboxBadge(ib) + ' Hlavní schránka') +
      '<div class="modal-body">' + body + '</div>');
    return;
  }
  const id = jsq(ib.id);
  body += '<div class="modal-section"><h4>Denní strop e-mailů</h4>' +
    '<div class="inline-edit"><input class="form-input" id="ib-cap" type="number" min="1" max="500" inputmode="numeric" placeholder="Výchozí (' +
    Number(_inboxes.per_inbox_daily_cap) + ')" value="' + (ib.cap_is_yours ? Number(ib.cold_cap) : '') + '">' +
    '<button class="btn btn-secondary" onclick="saveInboxCap(' + id + ')">Uložit</button></div>' +
    '<div class="form-hint">Prázdné pole znamená výchozí hodnotu. Zahřívané schránky začínají níž samy.</div></div>';
  body += '<div class="modal-section"><h4>Jméno odesílatele</h4>' +
    '<div class="inline-edit"><input class="form-input" id="ib-name" maxlength="100" placeholder="Jméno v odesílateli" value="' + escHtml(ib.name || '') + '">' +
    '<button class="btn btn-secondary" onclick="saveInboxName(' + id + ')">Uložit</button></div>' +
    '<div class="form-hint">Jméno, které lidé uvidí v poli Od.</div></div>';
  body += '<div class="modal-section"><h4>Odebrat tuto schránku</h4><p>rFlow z ní přestane odesílat a vlákna, která začala, skončí. Přihlášení zůstane v klíčence systému.</p>' +
    '<div class="inline-edit" style="margin-top:8px"><input class="form-input" id="ib-confirm" placeholder="Napište ' + escHtml(ib.address) + ' pro potvrzení">' +
    '<button class="btn btn-danger" onclick="removeInbox(' + id + ')">Odebrat</button></div></div>';

  const pauseBtn = ib.paused_reason
    ? '<button class="btn btn-primary" onclick="inboxAction(' + id + ',\'resume\')">Obnovit odesílání</button>'
    : '<button class="btn btn-secondary" onclick="inboxAction(' + id + ',\'pause\')"' + (ib.state === 'not_connected' ? ' disabled' : '') + '>Pozastavit</button>';
  inboxDialog(inboxDialogHead(escHtml(ib.address), inboxBadge(ib) + ' ' + escHtml(ib.name || '')) +
    '<div class="modal-body">' + body + '</div>' +
    '<div class="modal-foot"><button class="btn btn-ghost" onclick="testInbox(' + id + ')">Ověřit připojení</button>' + pauseBtn + '</div>');
}

async function inboxPost(path, body, done, keepOpen) {
  const r = await api(path, {method: 'POST', headers: {'Content-Type': 'application/json'},
                             body: JSON.stringify(body || {})});
  if (r && r.success) {
    if (done) showToast(done, 'success');
    if (!keepOpen) closeInboxDialog();
    loadInboxes();
  } else showToast((r && r.message) || 'To se nepodařilo.', 'error');
  return r;
}

function inboxAction(id, action) {
  inboxPost('/api/inboxes/' + encodeURIComponent(id) + '/' + action, {},
            action === 'pause' ? 'Schránka je pozastavená' : 'Schránka znovu odesílá');
}

function saveInboxCap(id) {
  const v = document.getElementById('ib-cap').value.trim();
  inboxPost('/api/inboxes/' + encodeURIComponent(id) + '/cap', {cap: v === '' ? null : Number(v)}, 'Strop je uložený');
}

function saveInboxName(id) {
  inboxPost('/api/inboxes/' + encodeURIComponent(id) + '/name',
            {name: document.getElementById('ib-name').value.trim()}, 'Jméno je uložené');
}

function removeInbox(id) {
  inboxPost('/api/inboxes/' + encodeURIComponent(id) + '/remove',
            {confirm: document.getElementById('ib-confirm').value.trim().toLowerCase()}, 'Schránka je odebraná');
}

async function testInbox(id) {
  showToast('Ověřuji připojení…', 'info');
  const r = await api('/api/inboxes/' + encodeURIComponent(id) + '/test', {method: 'POST'});
  if (r && r.success) showToast(r.detail || (r.ok ? 'Připojeno' : 'Nepřipojeno'), r.ok ? 'success' : 'error');
  else showToast((r && r.message) || 'Kontrola se nepodařila.', 'error');
}

// Adding an inbox

let _addKind = 'gmail';

function openAddInbox(kind) {
  if (kind) _addKind = kind;
  const can = (_inboxes && _inboxes.can_connect) || {};
  const picks = Object.keys(INBOX_KINDS).map(k =>
    '<button class="provider-pick' + (k === _addKind ? ' on' : '') + '" onclick="openAddInbox(\'' + k + '\')" aria-pressed="' + (k === _addKind) + '">' +
    '<b>' + INBOX_KINDS[k][0] + '</b><span>' + INBOX_KINDS[k][1] + '</span></button>').join('');
  let form = '<div class="form-group"><label class="form-label" for="add-address">E-mailová adresa</label>' +
    '<input class="form-input" id="add-address" type="email" autocomplete="off" placeholder="jmeno@vasedomena.cz" oninput="updateAddCommand()"></div>' +
    '<div class="form-row"><div class="form-group"><label class="form-label" for="add-name">Jméno odesílatele <span class="optional-tag">nepovinné</span></label>' +
    '<input class="form-input" id="add-name" maxlength="100" placeholder="Jméno, které lidé uvidí"></div>' +
    '<div class="form-group"><label class="form-label" for="add-warmup">Zahřívání od <span class="optional-tag">nepovinné</span></label>' +
    '<input class="form-input" id="add-warmup" type="date"></div></div>' +
    '<div class="form-hint" style="margin:-8px 0 16px">Nechte datum prázdné, pokud schránka už běžně odesílá.</div>';
  let note = '';
  if (_addKind === 'smtp') {
    form += '<div class="form-row"><div class="form-group"><label class="form-label" for="add-host">SMTP server</label>' +
      '<input class="form-input" id="add-host" placeholder="smtp.vasehost.cz"></div>' +
      '<div class="form-group" style="max-width:110px"><label class="form-label" for="add-port">Port</label>' +
      '<input class="form-input" id="add-port" type="number" value="587"></div></div>' +
      '<div class="form-group"><label class="form-label" for="add-password">Heslo nebo heslo aplikace</label>' +
      '<input class="form-input" id="add-password" type="password" autocomplete="new-password"></div>' +
      '<details class="more-fields"><summary>Uživatelské jméno a IMAP (pro čtení odpovědí)</summary>' +
      '<div class="form-group"><label class="form-label" for="add-user">Uživatelské jméno</label><input class="form-input" id="add-user" placeholder="Stejné jako adresa"></div>' +
      '<div class="form-row"><div class="form-group"><label class="form-label" for="add-imap">IMAP server</label><input class="form-input" id="add-imap" placeholder="Stejný jako SMTP server"></div>' +
      '<div class="form-group" style="max-width:110px"><label class="form-label" for="add-imap-port">Port</label><input class="form-input" id="add-imap-port" type="number" value="993"></div></div></details>';
    note = '<p class="form-hint">Heslo se uloží přímo do klíčenky systému. rFlow vám jej znovu neukáže.</p>';
  } else if (!can[_addKind]) {
    note = connectSetupNotice(_addKind);
  } else {
    note = '<p class="form-hint">Přihlášení ' + INBOX_KINDS[_addKind][0] + ' se otevře v prohlížeči na počítači, kde běží rFlow. Přihlaste se jako výše uvedená adresa.</p>';
  }
  note += '<div class="modal-section"><h4>Nebo z terminálu</h4><div class="cmd-copy"><code id="add-cmd"></code>' +
    '<button class="btn btn-secondary btn-sm" onclick="copyAddCommand()">Kopírovat</button></div></div>';
  const disabled = _addKind !== 'smtp' && !can[_addKind];
  inboxDialog(inboxDialogHead('Přidat schránku', 'Připojte schránku, kterou už máte. rFlow z ní odesílá a čte její odpovědi.') +
    '<div class="modal-body"><div class="provider-picks">' + picks + '</div><div style="height:16px"></div>' +
    '<div id="add-status"></div>' + form + note + '</div>' +
    '<div class="modal-foot"><button class="btn btn-ghost" onclick="closeInboxDialog()">Zrušit</button>' +
    '<button class="btn btn-primary" id="add-go" onclick="submitAddInbox()"' + (disabled ? ' disabled' : '') + '>' +
    (_addKind === 'smtp' ? 'Připojit' : 'Přihlásit se přes ' + (_addKind === 'gmail' ? 'Google' : 'Microsoft')) + '</button></div>');
  updateAddCommand();
}

function updateAddCommand() {
  const el = document.getElementById('add-cmd');
  if (!el) return;
  const addr = (document.getElementById('add-address').value || '').trim() || 'you@yourdomain.com';
  el.textContent = 'rflow inboxes connect ' + _addKind + ' --address ' + addr +
    (_addKind === 'smtp' ? ' --smtp-host smtp.vasehost.cz' : '');
}

function copyAddCommand() {
  const text = document.getElementById('add-cmd').textContent;
  navigator.clipboard.writeText(text).then(() => showToast('Zkopírováno', 'success'),
    () => showToast('Kopírování se nepodařilo. Označte příkaz ručně.', 'error'));
}

function addStatus(cls, html) {
  const el = document.getElementById('add-status');
  if (el) el.innerHTML = html ? '<div class="notice ' + cls + '">' + html + '</div>' : '';
}

// Where the browser sign-in's own app (Google OAuth client / Microsoft app
// registration) is set up, when it isn't yet or doesn't look real.
const CONNECT_SETUP = {
  gmail: {
    field: 'gmail-id',
    steps: [
      'V <a href="https://console.cloud.google.com/apis/library/gmail.googleapis.com" target="_blank" rel="noopener noreferrer">Google Cloud Console</a> vyberte nebo vytvořte projekt a zapněte Gmail API.',
      'V <a href="https://console.cloud.google.com/apis/credentials" target="_blank" rel="noopener noreferrer">Credentials</a> vytvořte OAuth client ID typu <b>Desktop app</b>.',
      'Vložte jeho Client ID a Client secret do Nastavení, do části Gmail, a uložte.',
      'Vraťte se sem a přihlaste se.',
    ],
  },
  microsoft: {
    field: 'm365-client',
    steps: [
      'V <a href="https://entra.microsoft.com" target="_blank" rel="noopener noreferrer">Entra</a> otevřete App registrations a zaregistrujte aplikaci jen pro svou organizaci.',
      'Přidejte redirect URI <code>http://localhost:8766</code> jako „Public client/native“.',
      'Vložte Application (client) ID a tenant ID do Nastavení, do části Microsoft 365, a uložte.',
      'Vraťte se sem a přihlaste se.',
    ],
  },
};

function connectSetupNotice(kind) {
  const setup = CONNECT_SETUP[kind];
  const problem = ((_inboxes && _inboxes.connect_problems) || {})[kind] || '';
  return '<div class="notice info"><b>' + escHtml(problem) + '</b>' +
    '<ol class="setup-steps">' + setup.steps.map(t => '<li>' + t + '</li>').join('') + '</ol>' +
    '<button class="btn btn-secondary btn-sm" onclick="openSettingsAt(\'' + setup.field + '\')">Otevřít Nastavení</button></div>';
}

function openSettingsAt(fieldId) {
  closeInboxDialog();
  const btn = Array.from(document.querySelectorAll('nav button'))
    .find(b => (b.getAttribute('onclick') || '').includes("'settings'"));
  showTab('settings', btn);
  setTimeout(() => {
    const el = document.getElementById(fieldId);
    if (!el) return;
    el.scrollIntoView({behavior: 'smooth', block: 'center'});
    el.focus({preventScroll: true});
  }, 300);
}

async function connectMainMailbox(kind) {
  const go = document.getElementById('main-go');
  if (go) go.disabled = true;
  const status = document.getElementById('main-status');
  const say = (cls, html) => { if (status) status.innerHTML = '<div class="notice ' + cls + '">' + html + '</div>'; };
  say('info', 'Otevírám přihlášení…');
  const r = await api('/api/inboxes/main/connect', {method: 'POST'});
  if (!r || !r.success) {
    if (go) go.disabled = false;
    say('bad', escHtml((r && r.message) || 'To se nepodařilo.'));
    return;
  }
  say('wait', 'V prohlížeči se otevřelo přihlášení ' + (kind === 'gmail' ? 'Google' : 'Microsoft') + '. ' +
    'Přihlaste se odesílací adresou a povolte přístup. Až budete hotovi, stránka se sama aktualizuje.');
  if (_inboxPoll) clearInterval(_inboxPoll);
  _inboxPoll = setInterval(async () => {
    const s = await api('/api/inboxes/connect/status');
    if (!s || s.state === 'waiting') return;
    clearInterval(_inboxPoll); _inboxPoll = null;
    if (s.state === 'connected') {
      showToast('Hlavní schránka je připojená', 'success');
      closeInboxDialog(); loadInboxes();
    } else {
      if (go) go.disabled = false;
      say('bad', escHtml(s.message || 'Přihlášení se nedokončilo.'));
    }
  }, 1500);
}

async function submitAddInbox() {
  const v = id => { const el = document.getElementById(id); return el ? el.value.trim() : ''; };
  const body = {address: v('add-address'), name: v('add-name'), warmup_started: v('add-warmup')};
  const go = document.getElementById('add-go');
  if (_addKind === 'smtp') {
    Object.assign(body, {smtp_host: v('add-host'), smtp_port: Number(v('add-port') || 587),
      password: document.getElementById('add-password').value, username: v('add-user'),
      imap_host: v('add-imap'), imap_port: Number(v('add-imap-port') || 993)});
  }
  go.disabled = true;
  addStatus('info', _addKind === 'smtp' ? 'Připojuji a ověřuji přihlášení…' : 'Otevírám přihlášení…');
  const r = await api('/api/inboxes/connect/' + _addKind, {method: 'POST',
    headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
  if (!r || !r.success) {
    go.disabled = false;
    addStatus('bad', escHtml((r && r.message) || 'To se nepodařilo.'));
    return;
  }
  if (_addKind === 'smtp') {
    showToast('Připojeno ' + r.address, 'success');
    if (!r.test_ok) showToast('Je připojeno, ale kontrola selhala: ' + (r.test_detail || ''), 'error');
    closeInboxDialog(); loadInboxes();
    return;
  }
  addStatus('wait', 'V prohlížeči se otevřelo přihlášení ' + (_addKind === 'gmail' ? 'Google' : 'Microsoft') + '. ' +
    'Přihlaste se jako <b>' + escHtml(body.address.toLowerCase()) + '</b> a povolte přístup. Až budete hotovi, stránka se sama aktualizuje.');
  _inboxPoll = setInterval(async () => {
    const s = await api('/api/inboxes/connect/status');
    if (!s || s.state === 'waiting') return;
    clearInterval(_inboxPoll); _inboxPoll = null;
    if (s.state === 'connected') {
      showToast('Připojeno ' + s.address, 'success');
      if (s.message) showToast('Je připojeno, ale kontrola selhala: ' + s.message, 'error');
      closeInboxDialog(); loadInboxes();
    } else {
      go.disabled = false;
      addStatus('bad', escHtml(s.message || 'Přihlášení se nedokončilo.'));
    }
  }, 1500);
}

async function loadActivity() {
  const el = document.getElementById('activity-list');
  const data = await api('/api/activity');
  if (!data) { el.innerHTML = offlineState(); return; }
  if (!data.length) {
    el.innerHTML = emptyState(icon('activity'), 'No activity yet',
      'rFlow hasn\'t taken any actions. Every prospect found, email written, and reply handled will appear here the moment it happens.');
    return;
  }
  let html = '<div class="card"><div class="timeline">';
  let day = '';
  for (const a of data) {
    const label = dayLabel(a.created_at);
    if (label !== day) { day = label; html += '<div class="tl-day">' + escHtml(label) + '</div>'; }
    html += '<div class="tl-item' + (a.agent === 'main' ? ' quiet' : '') + '"><span class="tl-time">' + timeOfDay(a.created_at) + '</span>' +
      '<span class="tl-icon">' + icon(own(AGENT_ICONS, a.agent) || 'activity') + '</span>' +
      '<span class="tl-text">' + actionText(a) + '</span>' +
      '<span class="tl-agent">' + escHtml(a.agent) + '</span></div>';
  }
  el.innerHTML = html + '</div></div>';
}

// ── Init & live refresh ──

loadRenameNotice();
loadToday();
loadTrend();
loadFunnel();
loadSetupStatus();
loadRuns();
loadTodayActivity();
loadSystemStatus();
checkBackendVersion();

loadLiveStatus();

setInterval(() => { if (!_locked) { loadSystemStatus(); checkBackendVersion(); } }, 8000);

// Live status panel: refreshed while the Today tab is open and visible.
setInterval(() => {
  if (!document.hidden && !_locked && currentTab === 'today') loadLiveStatus();
}, 10000);

// Nav counts stay live wherever you are, so "something needs me" is visible
// from any tab without polling that tab's contents.
setInterval(async () => {
  if (document.hidden || _locked || currentTab === 'today') return;
  const data = await api('/api/today');
  if (!data) return;
  navCount('nav-today', (data.items || []).filter(i => i.tone !== 'good').length);
  navCount('nav-outbox', (data.stats || {}).outbox_pending || 0);
  const inbox = await api('/api/inbox?folder=inbox&limit=1');
  if (inbox) navCount('nav-inbox', (inbox.counts || {}).unread || 0);
}, 20000);

// Data tabs: auto-refresh live views without clobbering anything in progress.
// Outbox, settings and help are deliberately excluded — re-rendering the desk
// under someone mid-decision loses their place, and settings may be mid-edit.
setInterval(() => {
  if (document.hidden || _locked) return;
  switch (currentTab) {
    case 'today': loadToday(); loadTrend(); loadFunnel(); loadRuns(); loadTodayActivity(); break;
    case 'companies': if (!companyDrill) loadCompanies(); break;
    case 'prospects': loadProspects(); break;
    case 'campaigns': loadCampaigns(); break;
    case 'conversations': loadConversations(); break;
    case 'inbox': loadInbox(); break;
    case 'operator': loadOperatorCenter(); break;
    case 'activity': loadActivity(); break;
    case 'inboxes': loadInboxes(); break;
    case 'usage': loadUsage(); break;
    case 'controls': loadSystemStatus(); break;
  }
}, 15000);


// ── Your company (rflow.offer): what rFlow writes from, and the offer ──

let _company = null;
let _offerIdeas = [];

function ce(t) {
  const d = document.createElement('div');
  d.textContent = t == null ? '' : String(t);
  return d.innerHTML;
}

function lines(list) { return (list || []).join('\n'); }
function splitLines(text) { return String(text || '').split('\n').map(x => x.trim()).filter(Boolean); }

async function loadCompany() {
  const body = document.getElementById('company-body');
  const data = await api('/api/company');
  if (!data) { body.innerHTML = offlineState(); return; }
  if (data.error) { body.innerHTML = `<p class="desc">${ce(data.error)}</p>`; return; }
  _company = data;
  const o = data.offer || {}, p = data.product || {}, icp = data.icp || {}, s = data.persona || {};
  const objections = Object.entries(p.objection_responses || {});
  body.innerHTML = `
  <section class="card company-card" aria-labelledby="co-offer-h">
    <div class="company-card-head">
      <h3 id="co-offer-h">Your offer</h3>
      <span class="hint">What every first email ends by offering</span>
    </div>
    ${o.proposed ? `<div class="offer-proposed">
      <div><span class="tag accent">Your agent proposed</span></div>
      <p class="offer-proposed-text">${ce(o.proposed.entry)}</p>
      ${o.proposed.why ? `<p class="desc">${ce(o.proposed.why)}</p>` : ''}
      <div class="offer-actions">
        <button class="btn btn-primary btn-sm" onclick="useProposedOffer()">Use this offer</button>
        <button class="btn btn-secondary btn-sm" onclick="dismissProposedOffer()">Dismiss</button>
      </div>
    </div>` : ''}
    <p class="desc">Each first email names something rFlow found about the prospect, says what it costs them, and offers this as the fix. Make it free, specific, and something you can deliver this week. ${o.entry ? '' : '<b>No offer yet</b>, so first emails end with a question instead. '}The easiest way to work it out is to ask your coding agent: <i>"Help me work out my rFlow offer."</i></p>
    <div class="form-group"><label class="form-label" for="offer-entry">Offer</label>
      <textarea class="form-input" id="offer-entry" rows="2" maxlength="300" placeholder="e.g. a written plan for getting you onto page one of Google">${ce(o.entry || '')}</textarea></div>
    <div class="offer-actions">
      <button class="btn btn-primary btn-sm" onclick="saveOffer()">Save offer</button>
      <button class="btn btn-secondary btn-sm" id="offer-preview-btn" onclick="previewOffer()">Preview an email</button>
      <button class="btn btn-secondary btn-sm" id="offer-suggest-btn" onclick="suggestOffers()">Suggest ideas</button>
    </div>
    <div id="offer-preview" class="offer-preview" hidden></div>
    <div id="offer-ideas" class="offer-ideas"></div>
  </section>

  <section class="card company-card" aria-labelledby="co-product-h">
    <div class="company-card-head"><h3 id="co-product-h">What you sell</h3></div>
    <div class="company-grid">
      <div class="form-group"><label class="form-label" for="co-p-name">Product or service</label>
        <input class="form-input" id="co-p-name" value="${ce(p.name)}"></div>
      <div class="form-group"><label class="form-label" for="co-p-pricing">Pricing</label>
        <input class="form-input" id="co-p-pricing" value="${ce(p.pricing)}"></div>
    </div>
    <div class="form-group"><label class="form-label" for="co-p-desc">What it is and who it's for</label>
      <textarea class="form-input" id="co-p-desc" rows="3">${ce(p.description)}</textarea></div>
    <div class="form-group"><label class="form-label" for="co-p-benefits">Key benefits <span class="hint">one per line</span></label>
      <textarea class="form-input" id="co-p-benefits" rows="4">${ce(lines(p.key_benefits))}</textarea></div>
    <div class="offer-actions"><button class="btn btn-primary btn-sm" onclick="saveCompanySection('product')">Save</button></div>
  </section>

  <section class="card company-card" aria-labelledby="co-icp-h">
    <div class="company-card-head"><h3 id="co-icp-h">Who you sell to</h3></div>
    <div class="company-grid">
      <div class="form-group"><label class="form-label" for="co-i-industries">Industries <span class="hint">one per line</span></label>
        <textarea class="form-input" id="co-i-industries" rows="4">${ce(lines(icp.industries))}</textarea></div>
      <div class="form-group"><label class="form-label" for="co-i-titles">Job titles <span class="hint">one per line</span></label>
        <textarea class="form-input" id="co-i-titles" rows="4">${ce(lines(icp.titles))}</textarea></div>
      <div class="form-group"><label class="form-label" for="co-i-size">Company size</label>
        <input class="form-input" id="co-i-size" value="${ce(icp.company_size)}"></div>
      <div class="form-group"><label class="form-label" for="co-i-geo">Where <span class="hint">one per line</span></label>
        <textarea class="form-input" id="co-i-geo" rows="2">${ce(lines(icp.geography))}</textarea></div>
    </div>
    <div class="offer-actions"><button class="btn btn-primary btn-sm" onclick="saveCompanySection('icp')">Save</button></div>
  </section>

  <section class="card company-card" aria-labelledby="co-sender-h">
    <div class="company-card-head"><h3 id="co-sender-h">Who it's from</h3>
      <span class="hint">${ce(s.company)}${s.email ? ' · ' + ce(s.email) : ''}</span></div>
    <div class="company-grid">
      <div class="form-group"><label class="form-label" for="co-s-name">Sender name <span class="hint">signed under every email</span></label>
        <input class="form-input" id="co-s-name" value="${ce(s.name)}"></div>
      <div class="form-group"><label class="form-label" for="co-s-role">Role</label>
        <input class="form-input" id="co-s-role" value="${ce(s.role)}"></div>
    </div>
    <div class="form-group"><label class="form-label" for="co-s-tone">Tone</label>
      <input class="form-input" id="co-s-tone" value="${ce(s.tone)}"></div>
    <div class="offer-actions"><button class="btn btn-primary btn-sm" onclick="saveCompanySection('persona')">Save</button></div>
  </section>

  <section class="card company-card" aria-labelledby="co-obj-h">
    <div class="company-card-head"><h3 id="co-obj-h">Objections and answers</h3>
      <span class="hint">How replies handle pushback</span></div>
    <div id="co-objections" class="company-objections">
      ${(objections.length ? objections : [['', '']]).map(([k, v], i) => objectionRow(k, v, i)).join('')}
    </div>
    <div class="offer-actions">
      <button class="btn btn-secondary btn-sm" onclick="addObjection()">Add an objection</button>
      <button class="btn btn-primary btn-sm" onclick="saveCompanySection('product', true)">Save</button>
    </div>
  </section>

  ${data.knowledge || data.competitors ? `<section class="card company-card" aria-labelledby="co-learned-h">
    <div class="company-card-head"><h3 id="co-learned-h">What rFlow learned from your site</h3>
      <span class="hint">From training. Retrain with <code>rflow train &lt;url&gt;</code></span></div>
    ${data.knowledge ? `<details class="company-learned"><summary>Product knowledge</summary><pre>${ce(data.knowledge)}</pre></details>` : ''}
    ${data.competitors ? `<details class="company-learned"><summary>Competitors</summary><pre>${ce(data.competitors)}</pre></details>` : ''}
  </section>` : ''}`;
  _offerIdeas = (o.entry_ideas || []).map(x => ({offer: x}));
  renderOfferIdeas();
  const badge = document.getElementById('nav-company');
  if (badge) badge.textContent = o.proposed ? '1' : '';
}

function objectionRow(k, v, i) {
  return `<div class="company-objection">
    <div class="form-group"><label class="form-label" for="co-ok-${i}">When they say</label>
      <input class="form-input co-ok" id="co-ok-${i}" value="${ce(k)}"></div>
    <div class="form-group"><label class="form-label" for="co-ov-${i}">Answer with</label>
      <textarea class="form-input co-ov" id="co-ov-${i}" rows="2">${ce(v)}</textarea></div>
  </div>`;
}

function addObjection() {
  const box = document.getElementById('co-objections');
  box.insertAdjacentHTML('beforeend', objectionRow('', '', box.children.length));
}

async function saveCompanySection(section, objectionsOnly) {
  const v = id => document.getElementById(id).value;
  let fields;
  if (section === 'product' && objectionsOnly) {
    const out = {};
    document.querySelectorAll('.company-objection').forEach(row => {
      const k = row.querySelector('.co-ok').value.trim(), a = row.querySelector('.co-ov').value.trim();
      if (k && a) out[k] = a;
    });
    fields = {objection_responses: out};
  } else if (section === 'product') {
    fields = {name: v('co-p-name'), pricing: v('co-p-pricing'), description: v('co-p-desc'),
              key_benefits: splitLines(v('co-p-benefits'))};
  } else if (section === 'icp') {
    fields = {industries: splitLines(v('co-i-industries')), titles: splitLines(v('co-i-titles')),
              company_size: v('co-i-size'), geography: splitLines(v('co-i-geo'))};
  } else if (section === 'persona') {
    fields = {name: v('co-s-name'), role: v('co-s-role'), tone: v('co-s-tone')};
  }
  const r = await api('/api/company', {method: 'POST', headers: {'Content-Type': 'application/json'},
                                       body: JSON.stringify({section, fields})});
  if (r && r.success) showToast(r.message, 'success');
  else showToast((r && r.message) || 'Couldn\'t save.', 'error');
}

function renderOfferIdeas() {
  const box = document.getElementById('offer-ideas');
  if (!box) return;
  if (!_offerIdeas.length) { box.innerHTML = ''; return; }
  box.innerHTML = '<div class="form-label">Ideas to start from (click one to put it in the box, then make it yours)</div>' +
    _offerIdeas.map((idea, i) => `<button type="button" class="offer-idea" onclick="useOfferIdea(${i})">
      <span class="offer-idea-text">${ce(idea.offer)}</span>
      ${idea.finding ? `<span class="offer-idea-meta">Pairs with: ${ce(idea.finding)}</span>` : ''}
      ${idea.why ? `<span class="offer-idea-meta">${ce(idea.why)}</span>` : ''}
    </button>`).join('');
}

function useOfferIdea(i) {
  const el = document.getElementById('offer-entry');
  el.value = _offerIdeas[i].offer;
  el.focus();
}

async function suggestOffers() {
  const btn = document.getElementById('offer-suggest-btn');
  btn.disabled = true; btn.textContent = 'Thinking...';
  document.getElementById('offer-ideas').innerHTML =
    '<p class="desc">rFlow is reading your product and coming up with offers that fit it...</p>';
  const r = await api('/api/offer/suggest', {method: 'POST'});
  btn.disabled = false; btn.textContent = 'Suggest ideas';
  if (!r || r.error || !r.ideas) { renderOfferIdeas(); showToast((r && r.error) || 'rFlow couldn\'t come up with offers just now. Try again.', 'error'); return; }
  _offerIdeas = r.ideas;
  renderOfferIdeas();
}

async function previewOffer() {
  const entry = document.getElementById('offer-entry').value.trim();
  if (!entry) { showToast('Write an offer first.', 'error'); return; }
  const btn = document.getElementById('offer-preview-btn');
  const box = document.getElementById('offer-preview');
  btn.disabled = true; btn.textContent = 'Writing...';
  box.hidden = false;
  box.innerHTML = '<p class="desc">Writing a sample first email for one of your prospects. Nothing is saved or sent.</p>';
  box.scrollIntoView({block: 'nearest', behavior: 'smooth'});
  const r = await api('/api/offer/preview', {method: 'POST', headers: {'Content-Type': 'application/json'},
                                            body: JSON.stringify({entry})});
  btn.disabled = false; btn.textContent = 'Preview an email';
  if (!r || !r.ok) { box.innerHTML = `<p class="desc">${ce((r && r.message) || 'The preview failed. Try again.')}</p>`; return; }
  box.innerHTML = `<div class="form-label">Sample for ${ce(r.to)} (not saved, not sent)</div>
    <div class="offer-mail"><div class="offer-mail-subject">${ce(r.subject)}</div><pre>${ce(r.body)}</pre></div>`;
  box.scrollIntoView({block: 'nearest', behavior: 'smooth'});
}

async function saveOffer(entryOverride) {
  const entry = entryOverride != null ? entryOverride : document.getElementById('offer-entry').value.trim();
  const r = await api('/api/offer', {method: 'POST', headers: {'Content-Type': 'application/json'},
                                     body: JSON.stringify({entry})});
  if (r && r.success) { showToast(r.message, 'success'); loadCompany(); }
  else showToast((r && r.message) || 'Couldn\'t save the offer.', 'error');
}

async function useProposedOffer() {
  if (_company && _company.offer && _company.offer.proposed) await saveOffer(_company.offer.proposed.entry);
}

async function dismissProposedOffer() {
  await api('/api/offer/propose', {method: 'DELETE'});
  loadCompany();
}

(function wireInboxDialog() {
  const d = document.getElementById('inbox-dialog');
  if (!d) return;
  d.addEventListener('close', () => { if (_inboxPoll) { clearInterval(_inboxPoll); _inboxPoll = null; } });
  d.addEventListener('click', e => { if (e.target === d) closeInboxDialog(); });
})();
