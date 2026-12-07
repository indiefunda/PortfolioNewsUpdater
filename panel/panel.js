let tickers = [];
let news = [];
function $(id){ return document.getElementById(id); }

// ---- tabs ----
function showTab(name){
  for(const p of document.querySelectorAll('.tabpane')){
    p.style.display = (p.id === 'pane-'+name) ? '' : 'none';
  }
  for(const b of document.querySelectorAll('.tab')){
    b.classList.toggle('active', b.dataset.tab === name);
  }
  try { localStorage.setItem('pn_tab', name); } catch(e) {}
  // Lazy per tab: each section loads only what it actually shows, and only the
  // first time. The mapping below follows where the elements really live:
  //   scan   : the ad-hoc form (no server state)
  //   setup  : auth status + VM status
  //   config : search-budget meter + the names/subsidiaries editor
  //   news   : schedule, run history, stored news, company lookup
  if(name === 'scan'){ once('status', refreshStatus); }
  // refreshStatus() fills BOTH the auth line and the VM line, so one key.
  if(name === 'setup'){ once('status', refreshStatus); }
  if(name === 'config'){ once('usage', loadUsage); once('meta', loadEffectiveMeta); }
  if(name === 'news'){
    once('cron', loadCron); once('logs', loadLogs);
    once('news', loadNews); once('lookup', loadLookup);
  }
}
function initTabs(){
  let want = 'scan';
  try { want = localStorage.getItem('pn_tab') || 'scan'; } catch(e) {}
  if(!document.getElementById('pane-'+want)) want = 'scan';
  showTab(want);
}
// Newline as a character code, NOT an escape sequence (triple-quoted Python string).
const NL = String.fromCharCode(10);
function showMsg(t, type){ const m=$('msg'); m.textContent=t; m.className='msg '+type;
  if(typeof clearTimeout === 'function') clearTimeout(window._msgTimer);
  window._msgTimer = setTimeout(()=>{ m.className='msg'; }, 8000); }
function numVal(v, dflt){
  if(v === undefined || v === null || v === '') return dflt;
  const n = Number(v);
  return isNaN(n) ? dflt : n;
}
function intField(id, dflt){
  const el = $(id);
  const raw = el ? String(el.value).trim() : '';
  if(raw === '') return dflt;
  const n = parseInt(raw, 10);
  return isNaN(n) ? dflt : n;
}
function errText(e, fallback){
  return String((e && e.message) ? e.message : (e || fallback || 'request failed'));
}

// The web-app link lives in the config (web_url) and in web_url.txt. These keep
// it one click away instead of buried among ~40 config keys.
let WEB_URL = '';
function setWebUrl(u){
  const raw = String(u || '').trim();
  WEB_URL = safeHref(raw);
  const b = $('webAppBtn');
  if (b) b.disabled = !WEB_URL;
  $('webAppUrl').textContent = WEB_URL || (raw ? 'Invalid web app URL (must start with http:// or https://)' : 'No web app link set - add it in the Configuration tab (Web view URL), or in config_local.json as the first key');
}
function openWebApp(){
  if (!WEB_URL || !safeHref(WEB_URL)){ showMsg('No valid http(s) web app link set yet - paste it into Configuration -> Web view URL.','err'); return; }
  window.open(WEB_URL, '_blank', 'noopener');
}
function copyWebUrl(){
  if (!WEB_URL){ showMsg('No web app link set yet.','err'); return; }
  if (navigator.clipboard && navigator.clipboard.writeText){
    navigator.clipboard.writeText(WEB_URL).then(
      () => showMsg('Copied: ' + WEB_URL, 'ok'),
      () => showMsg(WEB_URL, 'ok'));
  } else { showMsg(WEB_URL, 'ok'); }
}

function renderChips(){ const el=$('chips'); el.innerHTML='';
  tickers.forEach(t=>{ const c=document.createElement('span'); c.className='chip';
    c.innerHTML=t+' <button onclick="removeTicker(\''+t+'\')">&times;</button>'; el.appendChild(c); }); }
function addTicker(){ // Sanitize: only A-Z 0-9 . - (also blocks HTML/JS injection via quotes)
  const v = $('tickerInput').value.trim().toUpperCase().replace(/[^A-Z0-9.-]/g,'');
  if(v && !tickers.includes(v)){ tickers.push(v); renderChips(); } $('tickerInput').value=''; }
function removeTicker(t){ tickers=tickers.filter(x=>x!==t); renderChips(); }

async function api(path, body){
  const opts = body ? {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify(body)} : {};
  const r = await fetch(path, opts);
  // The panel answers a server-side failure with an HTML error page, so
  // r.json() blows up with "Unexpected token '<'" - a message that names
  // neither the endpoint nor the real problem.
  if(!r.ok){
    // Keep the server's explanation (e.g. "Refusing to save an empty
    // watchlist") instead of only "HTTP 400".
    let detail = '';
    try { const j = await r.json(); detail = (j && j.error) || ''; } catch(e) {}
    throw new Error(detail || (path + ' -> HTTP ' + r.status));
  }
  return r.json();
}

// Switching the provider auto-fills the correct base URL + a sensible model
// (Gemini has a real free tier - the $0 option for sharing the app).
function aiProviderChanged(){
  const p = $('aiProvider').value;
  if(p === 'gemini'){ $('aiBase').value = 'https://generativelanguage.googleapis.com/v1beta/openai'; $('aiModel').value = 'gemini-2.0-flash'; }
  else if(p === 'openai'){ $('aiBase').value = 'https://api.openai.com/v1'; $('aiModel').value = 'gpt-4o-mini'; }
  else { $('aiBase').value = 'https://api.deepseek.com'; $('aiModel').value = 'deepseek-v4-flash'; }
}

async function load(){
  const d = await api('/api/config');
  if(!d || !d.config){
    // Without this guard the next line throws "Cannot read properties of
    // undefined (reading 'tickers')", load() aborts, and the Setup and Config
    // tabs stay blank with no explanation - which looks exactly like "the tabs
    // are broken" rather than "the server did not answer".
    throw new Error('/api/config returned no config object (got: '
      + JSON.stringify(d === undefined ? null : d).slice(0, 120) + ')');
  }
  // Sanitize on load too - a hand-edited config_local.json could otherwise
  // inject into the chip onclick handlers.
  tickers = (d.config.tickers || []).map(t => String(t).toUpperCase().replace(/[^A-Z0-9.-]/g,'')).filter(Boolean);
  $('aiProvider').value = d.config.ai_provider || 'deepseek';
  $('aiModel').value = d.config.ai_model || 'deepseek-v4-flash';
  $('aiBase').value = d.config.ai_base_url || 'https://api.deepseek.com';
  $('enabledToggle').checked = !!d.config.enabled;
  // The server never sends real secrets any more - only a "configured" mask.
  // If the field is left untouched we send the mask back, which tells the
  // server to KEEP the stored key; typing a value replaces it.
  fillSecret('token', d.secrets.telegram_bot_token);
  fillSecret('chatid', d.secrets.telegram_chat_id);
  fillSecret('aikey', d.secrets.ai_api_key);
  fillSecret('tavilyKey', d.secrets.tavily_api_key);
  fillSecret('exaKey', d.secrets.exa_api_key);
  fillSecret('dsKey', d.secrets.deepseek_api_key);
  $('tickerMeta').value = JSON.stringify(d.config.ticker_meta || {}, null, 2);
  $('pushMode').value = d.config.push_mode || 'all';
  // Defaults come from the server's DEFAULT_CONFIG, so the three places that
  // used to disagree (2 vs 3, 30 vs 15, 900 vs 850) can no longer drift.
  const dflt = d.defaults || {};
  $('pushMinScore').value = numVal(d.config.push_min_score, numVal(dflt.push_min_score, 7));
  $('pushMinImportance').value = numVal(d.config.push_min_importance, numVal(dflt.push_min_importance, 5));
  $('pushMaxPerTicker').value = numVal(d.config.push_max_per_ticker, numVal(dflt.push_max_per_ticker, 2));
  $('webUrl').value = d.config.web_url || dflt.web_url || '';
  setWebUrl($('webUrl').value);
  const emails = d.config.web_allowed_emails || [];
  $('webEmails').value = Array.isArray(emails) ? emails.join(', ') : String(emails || '');
  $('retentionDays').value = numVal(d.config.news_retention_days, numVal(dflt.news_retention_days, 21));
  $('tavilyDaily').value = numVal(d.config.tavily_max_daily_searches, numVal(dflt.tavily_max_daily_searches, 30));
  $('tavilyMonthly').value = numVal(d.config.tavily_max_monthly_searches, numVal(dflt.tavily_max_monthly_searches, 900));
  $('tavilyMinFree').value = numVal(d.config.tavily_min_free_items, numVal(dflt.tavily_min_free_items, 4));
  window._exaDaily = numVal(d.config.exa_max_daily_searches, numVal(dflt.exa_max_daily_searches, 32));
  window._exaMonthly = numVal(d.config.exa_max_monthly_searches, numVal(dflt.exa_max_monthly_searches, 980));
  $('deepseekDaily').value = numVal(d.config.deepseek_max_daily_searches, numVal(dflt.deepseek_max_daily_searches, 100));
  $('deepseekMonthly').value = numVal(d.config.deepseek_max_monthly_searches, numVal(dflt.deepseek_max_monthly_searches, 2000));
  window._dsDaily = intField('deepseekDaily', 100);
  window._dsMonthly = intField('deepseekMonthly', 2000);
  // These have no input in the form, but they are real settings: carry the
  // current values through the upload so they are not silently reset.
  window._lookback = numVal(d.config.initial_lookback_hours, numVal(dflt.initial_lookback_hours, 24));
  window._maxItems = numVal(d.config.max_items_per_run, numVal(dflt.max_items_per_run, 40));
  window._maxDigest = numVal(d.config.max_digest_items, numVal(dflt.max_digest_items, 10));
  // Carried through so an upload does not silently reset a hand-tuned value
  // (the server preserves keys it is not sent; this used to be hardcoded 30).
  window._refreshDays = numVal(d.config.lookup_refresh_days, numVal(dflt.lookup_refresh_days, 30));
  const readErrors = d.read_errors || {};
  if (Object.keys(readErrors).length){
    // The file EXISTS but could not be parsed. Every field below is blank as a
    // result, so let nothing write that emptiness back over the real config.
    const bad = Object.keys(readErrors).join(', ');
    window._configBroken = true;
    const btn = $('uploadBtn');
    if (btn){ btn.disabled = true; btn.title = 'Fix '+bad+' first'; }
    showMsg('⚠️ ' + bad + ' could not be read (' + readErrors[Object.keys(readErrors)[0]] +
      '). Upload is disabled so your saved watchlist and keys are not overwritten. ' +
      'Fix the file (UTF-8 without BOM, valid JSON) and reload this panel.', 'err');
  }
  renderChips();
  pushModeChanged();
  // NOTHING else loads here on purpose. Every one of these calls shells out to
  // gcloud over ssh, and /api/status alone measured ~8 SECONDS. Firing five of
  // them on page load made the panel feel broken (and they contend for the same
  // gcloud). Each tab loads its own data the first time it is opened instead -
  // see showTab()/once().
  initTabs();
}

// Fetch something the first time it is needed, then remember it. Keeps the
// per-tab gcloud round-trips down to one visit instead of every page load.
const _loaded = {};
function once(key, fn){
  if(_loaded[key]) return;
  _loaded[key] = true;
  try {
    const res = fn();
    if(res && typeof res.catch === 'function'){
      res.catch(() => { _loaded[key] = false; });
    }
  } catch(e) { _loaded[key] = false; }
}
function reload(key, fn){ _loaded[key] = true; fn(); }

// A secret input: show a placeholder when one is stored, and mark it so save()
// knows the user did not replace it.
const SECRET_MASK = '__KEEP__';
function fillSecret(id, value){
  const el = $(id);
  el.value = (value === SECRET_MASK) ? '' : (value || '');
  el.placeholder = (value === SECRET_MASK) ? '•••••••• (saved - type to replace)' : '';
  el.dataset.saved = (value === SECRET_MASK) ? '1' : '';
  // A field the user has TOUCHED is no longer "the stored value". Without this
  // flag, emptying a masked field returned the mask again, so a leaked token
  // could never be cleared from the panel.
  el.dataset.dirty = '';
  el.oninput = function(){
    el.dataset.dirty = '1';
    if (el.dataset.saved === '1' && !el.value.trim()) {
      el.placeholder = '⚠️ will clear saved key on upload (reload to keep)';
    }
  };
}
function secretValue(id){
  const el = $(id);
  const v = el.value.trim();
  if (!el.dataset.dirty && !v && el.dataset.saved) return SECRET_MASK;
  return v;                       // typed value, or a deliberate clear
}
function pushModeChanged(){
  // push_min_score is only consulted in "score" mode. Showing it enabled in
  // "all" mode made a raised threshold look like a broken gate.
  const mode = $('pushMode').value;
  const box = $('pushMinScore');
  const label = $('pushMinScoreLabel');
  const score = (mode === 'score');
  box.disabled = !score;
  box.style.opacity = score ? '1' : '.45';
  if (label) label.textContent = score
    ? 'Push min importance (1–10, score mode)'
    : 'Push min importance (ignored in "all" mode)';
}

async function refreshStatus(){
  let d;
  try { d = await api('/api/status'); }
  catch(e){
    $('authStatus').innerHTML = '<span class="dot red"></span><b>Status check failed:</b> '+escapeHtml(errText(e));
    $('vmStatus').textContent = '—';
    throw e;
  }
  const a = $('authStatus');
  if(!d.gcloud){ a.innerHTML='<span class="dot red"></span><b>Google CLI not installed.</b>'; }
  else if(d.auth && d.auth.authed){ a.innerHTML='<span class="dot green"></span><b>Connected as:</b> '+escapeHtml(d.auth.account||'?'); }
  else { a.innerHTML='<span class="dot gray"></span><b>Not connected.</b>'; }
  const v = $('vmStatus');
  if(d.vm === null){ v.textContent = '— (create your free server below)'; }
  else { v.innerHTML = '<span class="dot '+(d.vm==='RUNNING'?'green':'gray')+'"></span><b>Server status:</b> '+escapeHtml(d.vm); }
}

async function authGoogle(){
  showMsg('Starting Google login...','ok');
  $('authFlow').style.display = 'none';
  let d;
  try { d = await api('/api/auth', {}); }
  catch(e){ showMsg('❌ '+errText(e, 'Could not start login'), 'err'); return; }
  if(d.url){
    $('authUrl').value = d.url;
    $('authFlow').style.display = 'block';
    showMsg('Open the URL below, then paste the code Google gives you.','ok');
  } else if(d.authed){
    showMsg('✅ Already connected'+(d.account?' as '+d.account:''),'ok');
    refreshStatus().catch(()=>{});
  } else {
    showMsg('❌ Could not start the login'+(d.output?': '+d.output.slice(0,160):''),'err');
  }
}

async function submitAuthCode(){
  const code = ($('authCode').value || '').trim();
  if(!code){ showMsg('Paste the verification code first.','err'); return; }
  showMsg('Finishing login...','ok');
  let d;
  try { d = await api('/api/auth_code', {code}); }
  catch(e){ showMsg('❌ '+errText(e, 'login failed'), 'err'); return; }
  if(d.ok){ showMsg('✅ Connected'+(d.account?' as '+d.account:''),'ok'); $('authFlow').style.display='none'; }
  else { showMsg('❌ '+(d.error||'login failed'),'err'); }
  refreshStatus().catch(()=>{});
}

async function createVM(){
  const btn = $('createVmBtn');
  if (btn) btn.disabled = true;
  showMsg('Creating/updating your free server...','ok');
  let d;
  try { d = await api('/api/create_vm', {}); }
  catch(e){ d = { ok:false, error:errText(e, 'create VM failed'), output:'' }; }
  finally { if (btn) btn.disabled = false; }
  $('log').textContent = d.output || d.error || '';
  showMsg(d.ok ? '✅ Server ready!' : '❌ '+(d.error||'create VM failed'), d.ok?'ok':'err');
  refreshStatus().catch(()=>{}); }

async function uploadConfig(){
  if (window._configBroken){
    showMsg('Not uploading: the saved configuration could not be read. Fix the file and reload the panel first.', 'err');
    return;
  }
  if (!tickers.length){
    showMsg('Add at least one ticker before uploading (an empty watchlist is refused).', 'err');
    return;
  }
  const secretIds = [['token','Telegram bot token'],['chatid','Telegram chat ID'],
    ['aikey','AI API key'],['tavilyKey','Tavily API key'],
    ['exaKey','EXA API key'],['dsKey','DeepSeek API key']];
  const clearing = secretIds.filter(([id]) => $(id).dataset.saved === '1' && secretValue(id) === '')
    .map(([,lbl]) => lbl);
  if (clearing.length && !confirm('You cleared saved secret(s): ' + clearing.join(', ')
      + '.' + NL + NL + 'Continue and erase them? (Cancel to keep your saved keys.)')) {
    return;
  }
  let tickerMeta = {};
  try { tickerMeta = JSON.parse($('tickerMeta').value || '{}'); }
  catch(e){ showMsg('❌ ticker_meta is not valid JSON: '+e.message, 'err'); return; }
  const btn = $('uploadBtn');
  const label = btn ? btn.textContent : '';
  const started = Date.now();
  // The upload copies the code AND runs setup_cloud.sh on the VM (apt + pip +
  // cron), so it routinely takes minutes. Without a live status the panel looked
  // frozen for the whole time and there was no way to tell "working" from
  // "hung" - the only output went to the log box in the Setup tab.
  if(btn){ btn.disabled = true; btn.textContent = '⏳ Uploading…'; }
  const tick = setInterval(() => {
    const s = Math.round((Date.now() - started) / 1000);
    const el = $('uploadStatus');
    if(el) el.textContent = '⏳ Uploading to the server… ' + s + 's elapsed. '
      + 'Copying the code and reinstalling the schedule on the VM is normal to take 2–5 minutes.';
  }, 1000);
  const el0 = $('uploadStatus');
  if(el0) el0.textContent = '⏳ Uploading to the server…';
  showMsg('Uploading to server...','ok');
  const sentSecrets = {
    token: secretValue('token'), chatid: secretValue('chatid'),
    aikey: secretValue('aikey'), tavilyKey: secretValue('tavilyKey'),
    exaKey: secretValue('exaKey'), dsKey: secretValue('dsKey'),
  };
  let d;
  try {
    d = await api('/api/upload', {
      tickers, enabled: $('enabledToggle').checked,
      ai_provider: $('aiProvider').value, ai_model: $('aiModel').value.trim(),
      ai_base_url: $('aiBase').value.trim(),
      telegram_bot_token: sentSecrets.token, telegram_chat_id: sentSecrets.chatid,
      ai_api_key: sentSecrets.aikey, tavily_api_key: sentSecrets.tavilyKey,
      exa_api_key: sentSecrets.exaKey, deepseek_api_key: sentSecrets.dsKey,
      ticker_meta: tickerMeta,
      push_mode: $('pushMode').value, push_min_score: intField('pushMinScore', 7),
      push_min_importance: intField('pushMinImportance', 5),
      push_max_per_ticker: intField('pushMaxPerTicker', 2),
      web_url: ($('webUrl').value||'').trim(),
      web_allowed_emails: ($('webEmails').value||'').trim(),
      news_retention_days: intField('retentionDays', 21),
      tavily_max_daily_searches: intField('tavilyDaily', 30),
      tavily_max_monthly_searches: intField('tavilyMonthly', 900),
      tavily_min_free_items: intField('tavilyMinFree', 4),
      deepseek_max_daily_searches: intField('deepseekDaily', 100),
      deepseek_max_monthly_searches: intField('deepseekMonthly', 2000),
      initial_lookback_hours: window._lookback != null ? window._lookback : undefined,
      max_items_per_run: window._maxItems != null ? window._maxItems : undefined,
      max_digest_items: window._maxDigest != null ? window._maxDigest : undefined,
      lookup_refresh_days: window._refreshDays != null ? window._refreshDays : undefined,
    });
  } catch(e) {
    d = { ok:false, error:errText(e) };
  } finally {
    clearInterval(tick);
    if(btn){ btn.disabled = false; btn.textContent = label || '🚀 Upload config to server'; }
  }
  const secs = Math.round((Date.now() - started) / 1000);
  if(d.ok || d.saved_locally){
    for(const [id] of secretIds){
      const sv = sentSecrets[id];
      fillSecret(id, sv ? SECRET_MASK : '');
    }
  }
  writeLog(d.output || d.error || '');
  setWebUrl($('webUrl').value);
  const st = $('uploadStatus');
  if(st){
    st.textContent = d.ok
      ? '✅ Uploaded in ' + secs + 's — the server is running this config and its schedule has been reinstalled.'
      : '❌ Upload failed after ' + secs + 's: ' + (d.error || 'unknown error');
  }
  showMsg(d.ok ? '✅ Config uploaded!' : '❌ '+(d.error||'upload failed'), d.ok?'ok':'err');
  loadCron().catch(()=>{}); loadNews().catch(()=>{}); }

// The upload and the run buttons are reachable from two tabs; the output goes to
// whichever log boxes exist so the user never has to hunt in another tab.
function writeLog(text){
  ['log','cfgLog'].forEach(id => { const el = $(id); if(el) el.textContent = text; });
}

function configTabVisible(){
  const p = $('pane-config');
  return !!(p && p.style.display !== 'none');
}

async function loadUsage(){
  let d;
  try { d = await api('/api/tavily'); }
  catch(e){ $('tavilyUsage').textContent = 'Usage: ❌ '+errText(e); throw e; }
  if(!d.ok){ $('tavilyUsage').textContent = 'Usage: ❌ '+(d.error||'?'); return; }
  const u = d.usage || {};
  const tv = u.tavily || {}, ex = u.exa || {}, ds = u.deepseek || {};
  const td = intField('tavilyDaily', 30), tm = intField('tavilyMonthly', 900);
  const ed = numVal(window._exaDaily, 32), em = numVal(window._exaMonthly, 980); // EXA caps (from your config)
  const dd = intField('deepseekDaily', numVal(window._dsDaily, 100));
  const dm = intField('deepseekMonthly', numVal(window._dsMonthly, 2000));
  $('tavilyUsage').textContent = 'Tavily: '+(tv.count||0)+'/'+td+' today · '+(tv.month_count||0)+'/'+tm+' mo ('+(tm?Math.round(100*(tv.month_count||0)/tm):0)+'% used)'
    + ' | EXA: '+(ex.count||0)+'/'+ed+' today · '+(ex.month_count||0)+'/'+em+' mo ('+(em?Math.round(100*(ex.month_count||0)/em):0)+'% used)'
    + ' | DeepSeek: '+(ds.count||0)+'/'+dd+' today · '+(ds.month_count||0)+'/'+dm+' mo ('+(dm?Math.round(100*(ds.month_count||0)/dm):0)+'% used)';
}

async function loadNews(){
  $('newsStatus').textContent = 'Fetching stored news from the server...';
  let d;
  try { d = await api('/api/news'); }
  catch(e){ $('newsStatus').textContent = '❌ '+errText(e, 'could not fetch news'); throw e; }
  if(!d.ok){ $('newsStatus').textContent = '❌ '+(d.error||'could not fetch news'); return; }
  news = d.news || [];
  $('newsStatus').textContent = news.length + ' stored item(s) (last ~3 weeks).';
  renderNews();
}

async function purgeJunk(){
  // Step 1: low-quality, unscored-orphan, off-topic MACRO, and quote/screener junk.
  if(!confirm('Step 1 of 2 - delete stored junk (low-score/unscored rows, off-topic MACRO, claim-farming, quote/screener cards, and unrelated items)?')) return;
  $('newsStatus').textContent = '🧹 Purging junk & updating hosted page...';
  let a;
  try { a = await api('/api/purge_junk', {}); }
  catch(e){ $('newsStatus').textContent = '❌ '+errText(e, 'junk purge failed'); return; }
  if(!a.ok){ $('newsStatus').textContent = '❌ '+(a.error||'junk purge failed'); return; }

  // Step 2: duplicate stories (including extra pushed copies of the same event).
  // Sized with a DRY RUN first so the user always sees what will be removed.
  $('newsStatus').textContent = '🔍 Checking for duplicate stories...';
  let b;
  try { b = await api('/api/purge_duplicates', {dry:true, include_pushed:true}); }
  catch(e){ $('newsStatus').textContent = '✅ '+a.output+' | ❌ '+errText(e, 'duplicate check failed'); loadNews().catch(()=>{}); return; }
  if(!b.ok){ $('newsStatus').textContent = '✅ '+a.output+' | ❌ '+(b.error||'duplicate check failed'); loadNews().catch(()=>{}); return; }
  const m = /ROWS=([0-9]+)/.exec(b.output||'');
  const n = m ? parseInt(m[1],10) : 0;
  if(!n){ $('newsStatus').textContent = '✅ '+a.output+' | ✅ No duplicate stories found.'; loadNews().catch(()=>{}); return; }
  const preview = (b.output||'').slice(0, 1200);
  if(!confirm('Step 2 of 2 - found '+n+' duplicate row(s) of the SAME story/event. Keep the single best copy of each and delete the rest? Preview: '+preview)) return;

  $('newsStatus').textContent = '🧹 Removing duplicates & syncing hosted page...';
  let c;
  try { c = await api('/api/purge_duplicates', {dry:false, include_pushed:true}); }
  catch(e){ $('newsStatus').textContent = '❌ '+errText(e, 'duplicate purge failed'); return; }
  $('newsStatus').textContent = c.ok ? ('✅ '+a.output+' | '+c.output) : '❌ '+(c.error||'duplicate purge failed');
  loadNews().catch(()=>{});
}

// One-off archive tidy for the rows written BEFORE one-row-per-event existed:
// the same announcement stored from a dozen outlets cannot be merged by any
// mechanical rule (they are worded too differently), so the AI groups them.
async function regroupEvents(){
  $('newsStatus').textContent = '🔍 Asking the AI which stored rows are the same event...';
  let b;
  try { b = await api('/api/regroup_events', {dry:true}); }
  catch(e){ $('newsStatus').textContent = '❌ '+errText(e, 'regroup failed'); return; }
  if(!b.ok){ $('newsStatus').textContent = '❌ '+(b.error||'regroup failed'); return; }
  const m = /ROWS=([0-9]+)/.exec(b.output||'');
  const n = m ? parseInt(m[1],10) : 0;
  if(!n){
    $('newsStatus').textContent = '✅ Every stored story is already a distinct event (nothing to merge).';
    return;
  }
  const preview = (b.output||'').slice(0, 1200);
  const pushed = (b.output||'').indexOf('[P]') !== -1;
  if(!confirm('The AI found '+n+' row(s) that are the SAME event as another stored row'
      +(pushed?' (including some that were pushed)':'')+'.'+NL+NL+'Keep one row per event and delete the rest?'+NL+NL+preview)) return;
  $('newsStatus').textContent = '🧠 Merging same-event rows...';
  let c;
  try { c = await api('/api/regroup_events', {dry:false}); }
  catch(e){ $('newsStatus').textContent = '❌ '+errText(e, 'regroup failed'); return; }
  $('newsStatus').textContent = c.ok ? ('✅ '+(c.output||'').split(NL).pop()) : '❌ '+(c.error||'regroup failed');
  loadNews().catch(()=>{});
}

function renderNews(){
  const q = $('newsFilter').value.trim().toLowerCase();
  const rows = news.filter(n => !q || JSON.stringify(n).toLowerCase().includes(q));
  if(!rows.length){ $('newsTableWrap').innerHTML = '<div class="empty">No stored news (or filter matches nothing).</div>'; return; }
  let html = '';
  for(const n of rows){
    const idx = news.indexOf(n);
    const raw = n.title_raw || '';
    const en = n.title_en || '';
    // Show the English title when we have one, and keep the original Chinese
    // underneath - the translation is a convenience, not a replacement.
    const title = en || raw;
    const untranslated = !en || en === raw;
    const imp = n.importance!=null ? '⭐'+escapeHtml(n.importance) : '—';
    const pushed = n.pushed ? '<span class="badge ok">pushed</span>' : '<span class="badge gray">stored</span>';
    const src = (n.source||'') + (n.lang==='zh' ? ' 🇨🇳' : '');
    // On-demand English for one row (no DB write).
    const enBtn = (n.lang==='zh' && untranslated && raw)
      ? ' <button class="btn-x" title="Translate this headline to English" onclick="translateRow('+idx+')">EN</button>' : '';
    // Google Translate proxy for the ARTICLE (works on any site, no API key).
    const safeUrl = safeHref(n.url);
    const gt = (safeUrl && n.lang==='zh')
      ? ' <a class="btn-x" style="text-decoration:none" target="_blank" rel="noopener" title="Open this article through Google Translate" '+
        'href="https://translate.google.com/translate?sl=auto&tl=en&u='+encodeURIComponent(safeUrl)+'">译</a>' : '';
    const zhSub = (raw && en && en !== raw)
      ? '<div style="color:var(--muted);font-size:11px">'+escapeHtml(raw.slice(0,110))+'</div>' : '';
    // One row per EVENT now: show how many outlets carried it, and the other
    // outlets' headlines on hover, so a merged story still looks well-sourced.
    const outlets = parseInt(n.sources_count, 10) || 1;
    const outletBadge = outlets > 1
      ? ' <span class="badge" title="'+escapeHtml(n.also_seen||'')+'">'+escapeHtml(outlets)+' outlets</span>' : '';
    html += '<tr><td><button class="btn-x" title="Delete this item from the stored news" '+
      'onclick="deleteNews('+idx+')">✕</button></td>'+
      '<td>'+escapeHtml(n.first_seen||'')+'</td><td>'+escapeHtml(n.ticker||'')+'</td>'+
      '<td>'+escapeHtml(src)+'</td><td>'+escapeHtml(n.category||'')+'</td><td>'+imp+'</td>'+
      '<td>'+pushed+'</td><td>'+(safeUrl?'<a href="'+escapeHtml(safeUrl)+'" target="_blank" rel="noopener">'+escapeHtml(title)+'</a>':escapeHtml(title))+
      enBtn+gt+outletBadge+zhSub+'</td></tr>';
  }
  $('newsTableWrap').innerHTML = '<div class="tablewrap"><table><thead><tr><th></th><th>Seen (ET)</th><th>Ticker</th><th>Source</th><th>Cat</th><th>Imp</th><th>Status</th><th>Title</th></tr></thead><tbody>'+html+'</tbody></table></div>';
}

// Translate ONE row on demand (display only - the server does not touch the DB).
async function translateRow(idx){
  const n = news[idx];
  if(!n) return;
  const text = n.title_en && n.title_en !== n.title_raw ? n.title_en : (n.title_raw || '');
  if(!text) return;
  $('newsStatus').textContent = 'Translating...';
  let d;
  try { d = await api('/api/translate', {texts:[text]}); }
  catch(e){ $('newsStatus').textContent = '❌ '+errText(e, 'translation failed'); return; }
  if(d.ok && d.translations && d.translations[0]){
    n.title_en = d.translations[0];
    $('newsStatus').textContent = '✅ Translated.';
    renderNews();
  } else {
    $('newsStatus').textContent = '❌ '+(d.error||'translation failed');
  }
}

// Bulk: fill in English titles for stored items that have none (server-side).
async function translateAll(){
  $('newsStatus').textContent = 'Translating stored headlines (one AI call per ~25 items)...';
  let d;
  try { d = await api('/api/translate_stored', {limit:150}); }
  catch(e){ $('newsStatus').textContent = '❌ '+errText(e, 'translation failed'); return; }
  $('newsStatus').textContent = d.ok
    ? '✅ Translated '+d.translated+' of '+d.considered+' item(s).'
    : '❌ '+(d.error||'translation failed');
  if(d.ok) loadNews().catch(()=>{});
}

async function deleteNews(idx){
  const n = news[idx];
  if(!n) return;
  const title = (n.title_en || n.title_raw || '').slice(0, 90);
  let msg = 'Delete this stored item?'+NL+NL+title+NL+NL+
            (n.ticker||'')+' - '+(n.source||'')+' - '+(n.first_seen||'');
  if(n.pushed) msg += NL+NL+'It was already PUSHED to Telegram. This also clears the '+
                      'dedup memory for it, so the same story can reach you again '+
                      'if it is re-reported.';
  else msg += NL+NL+'It was never pushed, so this only removes it from the browser view.';
  if(!confirm(msg)) return;
  $('newsStatus').textContent = 'Deleting item on the server...';
  let d;
  try {
    d = await api('/api/delete_news', {ticker:n.ticker, source:n.source,
                                       item_hash:n.item_hash, pushed: n.pushed?1:0});
  } catch(e) {
    $('newsStatus').textContent = '❌ '+errText(e, 'delete failed');
    return;
  }
  if(d.ok){
    // Re-resolve by object reference so concurrent deletions never splice the wrong row.
    const curIdx = news.indexOf(n);
    if(curIdx >= 0) news.splice(curIdx, 1);
    $('newsStatus').textContent = '✅ Deleted. '+news.length+' stored item(s) left.';
    renderNews();
  } else {
    $('newsStatus').textContent = '❌ '+(d.error||'delete failed');
  }
}

async function loadEffectiveMeta(){
  let d;
  try { d = await api('/api/effective_meta'); }
  catch(e){ throw e; }
  if(!d.ok || !d.meta){ return; }
  window._effective = d.meta;
  const t = $('metaTicker').value.trim().toUpperCase();
  if(t && d.meta[t]) fillMetaEditor(t);
}

// Show what the app REALLY searches for a ticker: the user's config merged
// with everything auto-discovery found. Previously the box showed only the
// user's own config, which is why it looked empty for HUIZ/YB/CAAS/LU while
// the app was in fact searching discovered subsidiaries for them.
function fillMetaEditor(ticker){
  const m = (window._effective || {})[ticker];
  const box = $('metaEdit');
  if(!m){ box.value = ''; $('metaEditStatus').textContent = 'No profile known for '+ticker+' yet - run the updater once.'; return; }
  const show = (list) => (list && list.length) ? list.join(', ') : '';
  const subs = [].concat(m.subsidiaries_zh || [], m.subsidiaries_other || []);
  box.value = [
    'name_zh: ' + (m.name_zh || ''),
    'name_en: ' + (m.name_en || ''),
    'aliases_zh (comma separated): ' + show(m.aliases_zh),
    'aliases_en (comma separated): ' + show(m.aliases_en),
    'subsidiaries (comma separated): ' + show(subs),
    'website: ' + (m.website || ''),
    'hk_code (HK listing, e.g. 06623): ' + (m.hk_code || '')
  ].join(NL);
  const zh = (m.search_terms_zh || []).join(' / ');
  $('metaEditStatus').innerHTML =
    '<b>Actually searching '+escapeHtml(ticker)+' with:</b> '+escapeHtml(zh)+
    (m.search_terms_en && m.search_terms_en.length ? '<br>EN: '+escapeHtml(m.search_terms_en.join(' / ')) : '')+
    '<br><span style="color:var(--muted)">Applying this box makes it AUTHORITATIVE for '+escapeHtml(ticker)+
    ': delete a name and it is removed from the search (an empty line clears that list).</span>';
}

// Turn the editor back into the ticker_meta JSON shape and merge it into the box.
function applyMetaEdit(){
  const t = $('metaTicker').value.trim().toUpperCase();
  if(!t){ showMsg('Type a ticker first.','err'); return; }
  const lines = {};
  for(const line of $('metaEdit').value.split(NL)){
    const i = line.indexOf(':');
    if(i > 0){
      const rawKey = line.slice(0,i).trim().toLowerCase();
      const paren = rawKey.indexOf('(');
      const key = (paren > 0 ? rawKey.slice(0, paren) : rawKey).trim();
      lines[key] = line.slice(i+1).trim();
    }
  }
  let meta = {};
  try { meta = JSON.parse($('tickerMeta').value || '{}'); } catch(e){ meta = {}; }
  const split = (s) => String(s||'').split(',').map(x=>x.trim()).filter(Boolean);
  const subs = split(lines['subsidiaries']);
  const entry = Object.assign({}, meta[t] || {});
  // The editor shows the EFFECTIVE profile (config + discovery), so applying it
  // is an explicit "this is the truth" action: `authoritative` makes the server
  // REPLACE the list fields instead of unioning them. Without it a wrong
  // auto-discovered alias could never be deleted - clearing the line did
  // nothing, while the panel said "your entries always win".
  entry.authoritative = true;
  if (lines['name_zh'] !== undefined) entry.name_zh = lines['name_zh'];
  if (lines['name_en'] !== undefined) entry.name_en = lines['name_en'];
  if (lines['aliases_zh'] !== undefined) entry.aliases_zh = split(lines['aliases_zh']);
  if (lines['aliases_en'] !== undefined) entry.aliases_en = split(lines['aliases_en']);
  if (lines['subsidiaries'] !== undefined){
    // Keep Chinese and Latin names in the right buckets.
    entry.subsidiaries_zh = subs.filter(s => /[一-鿿]/.test(s));
    entry.subsidiaries_other = subs.filter(s => !/[一-鿿]/.test(s));
  }
  if (lines['website'] !== undefined) entry.website = lines['website'];
  if (lines['hk_code'] !== undefined) entry.hk_code = lines['hk_code'].replace(/[^0-9]/g, '');
  meta[t] = entry;
  $('tickerMeta').value = JSON.stringify(meta, null, 2);
  showMsg('✅ '+t+' updated in the JSON below. Press "Upload config to server" to apply.', 'ok');
}

async function adhocScan(){
  const t = ($('adhocTicker').value || '').trim().toUpperCase().replace(/[^A-Z0-9.-]/g,'');
  if(!t){ showMsg('Type a ticker first.','err'); return; }
  const days = $('adhocDays').value || 75;
  $('adhocStatus').textContent = 'Scanning '+t+' (discovery + deep search + AI). This takes 1-3 minutes...';
  $('adhocResult').innerHTML = '';
  let d;
  try { d = await api('/api/adhoc_scan', {ticker:t, days:days}); }
  catch(e){ $('adhocStatus').textContent = '❌ '+errText(e, 'scan failed'); return; }
  if(!d.ok){
    $('adhocStatus').textContent = '❌ '+(d.error||'scan failed');
    if(d.log && d.log.length){ $('adhocResult').innerHTML = '<div class="log">'+escapeHtml(d.log.join(NL))+'</div>'; }
    return;
  }
  renderAdhoc(d);
}

function sentiBadge(s){
  const v = String(s||'neutral').toLowerCase();
  const map = {positive:['ok','▲ positive'], negative:['err','▼ negative'],
               neutral:['gray','● neutral'], bullish:['ok','▲ bullish'],
               bearish:['err','▼ bearish'], mixed:['gray','◆ mixed']};
  const [cls, label] = map[v] || map.neutral;
  return '<span class="badge '+cls+'">'+label+'</span>';
}

function renderAdhoc(d){
  const p = d.profile || {}, o = d.overall || {}, c = d.cost || {};
  const zh = (p.search_terms_zh || []).join(' / ');
  const en = (p.search_terms_en || []).join(' / ');
  let html = '';
  // ---- profile + overall sentiment ----
  html += '<div class="hint" style="margin-top:10px"><b>'+escapeHtml(d.ticker)+'</b> — '+
          escapeHtml(p.name_zh||'')+(p.name_en?' / '+escapeHtml(p.name_en):'')+
          '<br><b>Names searched:</b> '+escapeHtml(zh)+(en?'<br><b>EN:</b> '+escapeHtml(en):'')+
          '<br><span style="color:var(--muted)">Lookback '+escapeHtml(d.lookback_days)+' days · '+
          escapeHtml(String((d.articles||[]).length))+' article(s)'+
          ((c.duplicates_merged)?' ('+escapeHtml(String(c.duplicates_merged))+' same-event copies merged)':'')+
          ' · cost: '+
          escapeHtml(String(c.tavily_searches||0))+' Tavily search(es), '+
          escapeHtml(String(c.ai_calls||0))+' AI call(s) · nothing saved</span></div>';
  if(o.summary){
    html += '<div class="card" style="margin-top:10px;background:#12151c">'+
      '<div style="margin-bottom:6px">'+sentiBadge(o.sentiment)+
      (o.confidence!=null?' <span class="badge gray">confidence '+escapeHtml(String(o.confidence))+'/10</span>':'')+
      (o.counts?' <span class="badge gray">'+escapeHtml(String(o.counts.positive||0))+' pos / '+
        escapeHtml(String(o.counts.negative||0))+' neg / '+
        escapeHtml(String(o.counts.neutral||0))+' neu</span>':'')+'</div>'+
      '<div style="font-size:13px;line-height:1.5">'+escapeHtml(o.summary)+'</div>'+
      ((o.themes&&o.themes.length)?'<div class="hint">Themes: '+escapeHtml(o.themes.join(', '))+'</div>':'')+
      '</div>';
  }
  // ---- the articles ----
  const rows = d.articles || [];
  if(rows.length){
    let body = '';
    for(const a of rows){
      const imp = a.importance!=null ? '⭐'+escapeHtml(a.importance) : '—';
      const outlets = parseInt(a.sources_count, 10) || 1;
      const outletBadge = outlets>1
        ? ' <span class="badge" title="'+escapeHtml((a.also_seen||[]).join(' | '))+'">'+escapeHtml(outlets)+' outlets</span>' : '';
      const recycledBadge = a.recycled
        ? ' <span class="badge gray" title="The model flagged this as a recycled/older story already covered">recycled</span>' : '';
      const safeUrl = safeHref(a.url);
      body += '<tr'+(a.recycled?' style="opacity:.6"':'')+'><td>'+escapeHtml(a.date||'')+'</td>'+
        '<td>'+escapeHtml(a.source||'')+'</td>'+
        '<td>'+imp+'</td>'+
        '<td>'+sentiBadge(a.sentiment)+'</td>'+
        '<td>'+escapeHtml(a.category||'')+'</td>'+
        '<td>'+(safeUrl?'<a href="'+escapeHtml(safeUrl)+'" target="_blank" rel="noopener">'+escapeHtml(a.title_en||a.title)+'</a>':escapeHtml(a.title_en||a.title))+
        recycledBadge+outletBadge+
        (a.lang==='zh' && safeUrl ? ' <a class="btn-x" style="text-decoration:none" target="_blank" rel="noopener" title="Open through Google Translate" href="https://translate.google.com/translate?sl=auto&tl=en&u='+encodeURIComponent(safeUrl)+'">译</a>' : '')+
        (a.reason?'<div style="color:var(--muted);font-size:11px">'+escapeHtml(a.reason)+'</div>':'')+
        (a.impact?'<div style="color:var(--muted);font-size:11px">→ '+escapeHtml(a.impact)+'</div>':'')+
        '</td></tr>';
    }
    html += '<div class="tablewrap"><table><thead><tr><th>Date</th><th>Source</th><th>Imp</th><th>Sentiment</th><th>Cat</th><th>Article</th></tr></thead><tbody>'+body+'</tbody></table></div>';
  }
  $('adhocResult').innerHTML = html;
  $('adhocStatus').textContent = '✅ Done. Nothing was saved — this scan left no trace.';
}

async function loadLookup(){
  $('lookupStatus').textContent = 'Fetching company lookup from the server...';
  let d;
  try { d = await api('/api/lookup'); }
  catch(e){ $('lookupStatus').textContent = '❌ '+errText(e, 'could not fetch lookup'); throw e; }
  if(!d.ok){ $('lookupStatus').textContent = '❌ '+(d.error||'could not fetch lookup'); return; }
  $('lookupView').value = JSON.stringify(d.lookup || {}, null, 2);
  const n = Object.keys(d.lookup || {}).length;
  $('lookupStatus').textContent = n + ' company profile(s) on the server. New tickers get looked up + populated automatically on the next run.';
}

async function rediscover(){
  if(!confirm('Force a re-discovery of all tickers now? (~1-2 Tavily searches + 1 AI call per ticker; new subsidiaries will be alerted on Telegram)')) return;
  $('lookupStatus').textContent = '🔍 Re-discovering subsidiaries on the server...';
  let d;
  try { d = await api('/api/rediscover', {}); }
  catch(e){ $('lookupStatus').textContent = '❌ '+errText(e, 'failed'); return; }
  $('lookupStatus').textContent = d.ok ? '✅ Discovery done: '+d.output : '❌ '+(d.error||'failed');
  loadLookup().catch(()=>{});
}

async function loadCron(){
  $('cronStatus').textContent = 'Checking schedule...';
  let d;
  try { d = await api('/api/cron'); }
  catch(e){ $('cronStatus').innerHTML='<span class="dot red"></span><b>Schedule check failed:</b> '+escapeHtml(errText(e)); throw e; }
  const c = d.cron; const el = $('cronStatus');
  if(!c){ el.innerHTML='<span class="dot gray"></span><b>Could not reach server.</b>'; return; }
  const daemon = String(c.cron_daemon_active||'').trim();
  if(c.active === 'active'){
    el.innerHTML = '<span class="dot green"></span><b>Schedule armed (2x daily, Mon–Fri).</b> Runs at 00:00 ET (China morning) and 09:15 ET (15 min before the US open). Both are outside DeepSeek peak pricing; auto-adjusts for DST.<br><span style="color:var(--muted)">'+escapeHtml(c.cron_line||'')+'</span>';
  } else if(c.installed && daemon !== 'active'){
    // Jobs exist but cron cannot run them - say so instead of "not installed".
    el.innerHTML = '<span class="dot red"></span><b>Schedule installed but the cron daemon is '+escapeHtml(daemon||'not running')+'.</b> Fix on the server: <code>sudo systemctl enable --now cron</code><br><span style="color:var(--muted)">'+escapeHtml(c.cron_line||'')+'</span>';
  } else {
    el.innerHTML = '<span class="dot red"></span><b>Schedule not installed.</b> Upload config (Step 3) to install it. cron: '+escapeHtml(daemon||'unknown');
  }
}

async function runNow(withSnapshot){
  showMsg('Running the real updater on the server now...','ok');
  const onConfig = configTabVisible();
  const cfgBtn = onConfig ? $('uploadStatus') : null;
  const started = Date.now();
  if(cfgBtn) cfgBtn.textContent = '▶ Running the real updater on the server… (0s)';
  const tick = cfgBtn ? setInterval(() => {
    cfgBtn.textContent = '▶ Running the real updater on the server… ('
      + Math.round((Date.now() - started) / 1000) + 's)';
  }, 1000) : null;
  let d;
  try {
    d = await api('/api/run_now' + (withSnapshot ? '?snapshot=1' : ''), {snapshot: withSnapshot?1:0});
  } catch(e) {
    d = { ok:false, error:errText(e) };
  } finally {
    if(tick) clearInterval(tick);
  }
  writeLog(d.output || d.error || '');
  // Reflect what actually happened instead of a generic "test works" message.
  const out = d.output || '';
  const secs = Math.round((Date.now() - started) / 1000);
  let msg = '';
  if(out.includes('Digest sent') || out.includes('snapshot sent')) msg = '✅ Real run done - Telegram message sent.';
  else if(out.includes('No items to push') || out.includes('No new items') || out.includes('nothing to do') || out.includes('nothing sent')) msg = 'ℹ️ Run done - nothing NEW to send (dedup). ' + (withSnapshot ? 'No notable news in the last 24h.' : 'Try 📊 Run now + snapshot for the current picture.');
  else msg = d.ok ? '✅ Real run completed (see log).' : '❌ '+(d.error||'run failed');
  if(cfgBtn) cfgBtn.textContent = '▶ Run finished in ' + secs + 's — ' + msg.replace(/^[^0-9A-Za-z]*/, '');
  showMsg(msg, d.ok?'ok':'err');
  loadLogs().catch(()=>{}); }

// Status badge for a run-history row. Only a genuine failure is red:
//   ran         - completed
//   interrupted - the run stopped because its OUTPUT READER went away (closed
//                 window, killed pipe). Nothing in the pipeline failed.
//   disabled    - the updater is switched off in config
//   anything else (error, ...) - a real failure, red
function runBadge(status){
  const s = String(status||'?');
  if(s === 'ran')         return '<span class="badge ok">ran</span>';
  if(s === 'interrupted') return '<span class="badge warn">interrupted</span>';
  if(s === 'disabled')    return '<span class="badge gray">disabled</span>';
  return '<span class="badge err">'+escapeHtml(s)+'</span>';
}

async function loadLogs(){
  $('logStatus').textContent = 'Fetching run history...';
  let d;
  try { d = await api('/api/logs'); }
  catch(e){
    const msg = errText(e, 'could not fetch run history');
    $('logStatus').textContent = '❌ '+msg;
    $('logTableWrap').innerHTML = '<div class="empty">'+escapeHtml(msg)+'</div>';
    throw e;
  }
  const logs = d.logs || [];
  const wrap = $('logTableWrap');
  // "No runs yet" and "cannot reach the server" used to look identical.
  if(d.error){ $('logStatus').textContent = '❌ '+d.error; wrap.innerHTML='<div class="empty">'+escapeHtml(d.error)+'</div>'; return; }
  if(!logs.length){ $('logStatus').textContent='No runs recorded yet.'; wrap.innerHTML='<div class="empty">No run history yet.</div>'; return; }
  $('logStatus').textContent = logs.length + ' run(s) recorded.';
  let rows='';
  for(const r of logs.slice(0,10)){
    rows += '<tr><td>'+escapeHtml(r.timestamp||'—')+'</td><td>'+runBadge(r.status)+'</td>'+
      '<td>'+escapeHtml(r.tickers_checked||0)+'</td><td>'+escapeHtml(r.new_items||0)+'</td>'+
      '<td>'+escapeHtml(r.sent_items||0)+'</td><td>'+(r.duration_sec!=null?escapeHtml(r.duration_sec)+'s':'—')+'</td></tr>';
    // The reason, on its own line, for anything that did not simply "run".
    if(r.error){
      rows += '<tr class="detail"><td colspan="6">'+escapeHtml(r.error)+'</td></tr>';
    }
    // Per-source detail: "ran / 0 new" is otherwise indistinguishable from a
    // quiet day, so show what each source actually contributed and flag the ones
    // that have been silent for several runs.
    const stats = r.source_stats || {};
    const names = Object.keys(stats);
    if(names.length){
      const parts = names.map(n => n + ' ' + (stats[n].kept||0) + '/' + (stats[n].fetched||0) +
        (stats[n].failed ? ' (' + stats[n].failed + ' failed)' : ''));
      rows += '<tr class="detail"><td colspan="6" style="font-size:12px;color:#8b93a7">sources: '+
        escapeHtml(parts.join(' · '))+'</td></tr>';
    }
    for(const w of (r.source_warnings || [])){
      rows += '<tr class="detail"><td colspan="6" style="color:#f87171">⚠️ '+escapeHtml(w)+'</td></tr>';
    }
  }
  wrap.innerHTML = '<div class="tablewrap"><table><thead><tr><th>Time (ET)</th><th>Status</th><th>Tickers</th><th>New</th><th>Sent</th><th>Duration</th></tr></thead><tbody>'+rows+'</tbody></table></div>';
}

function escapeHtml(s){ return String(s).replace(/[&<>"']/g, c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }
// Escaping does not make a URL safe: `javascript:` contains no HTML-special
// character. Only http(s) may become a link (a feed can carry any scheme).
// indexOf, not a regex: this HTML lives in a Python string, where the escaped
// slashes a URL regex needs would be interpreted by Python first.
function safeHref(u){
  var s = String(u||'').trim(), low = s.toLowerCase();
  return (low.indexOf('http://') === 0 || low.indexOf('https://') === 0) ? s : '';
}

load().catch(function(e){
  // Without this, a failed /api/config left every pane hidden and nothing on
  // screen explaining why - and the next click could have overwritten the
  // config with the empty form. Show the error, reveal the tab, refuse uploads.
  window._configBroken = true;
  const b = $('uploadBtn');
  if (b){ b.disabled = true; b.title = 'Configuration could not be loaded'; }
  showMsg('Could not load the configuration: ' + (e && e.message ? e.message : e) +
    ' - Upload is disabled until this is fixed.', 'err');
  try { showTab('config'); } catch(_) {}
});
