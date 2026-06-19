const headers = () => ({ 'Content-Type': 'application/json' });
const $ = id => document.getElementById(id);
const PAGE_SIZE = 10;
const state = {
  sleepingPage: 1,
  eventsPage: 1,
  bulkTimer: null,
  bulkTargets: [],
  activePanel: localStorage.getItem('active_panel') || 'sleeperPanel'
};
function rel(path){ return path.replace(/^\//, ''); }
function fmt(t){ return t ? new Date(t).toLocaleString() : '-'; }
function pct(v){ return `${Number(v || 0).toFixed(2)}%`; }
function esc(v){ return String(v ?? '').replace(/[&<>'"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;',"'":'&#39;','"':'&quot;'}[c])); }
function msg(s, bad=false){ const el=$('message'); el.textContent=s; el.style.color=bad?'#b91c1c':'#065f46'; }
function bulkMsg(s, bad=false){ const el=$('bulkNotice'); if(!el){ if(bad) alert(s); return; } el.textContent=s || ''; el.style.color=bad?'#b91c1c':'#6b7280'; }
async function api(path, opts={}){
  const r = await fetch(rel(path), { ...opts, headers: { ...headers(), ...(opts.headers||{}) }});
  if(!r.ok) throw new Error(`${r.status} ${await r.text()}`);
  return await r.json();
}
function todayLocal(){ const d=new Date(); d.setMinutes(d.getMinutes()-d.getTimezoneOffset()); return d.toISOString().slice(0,10); }
function showPanel(panelId){
  state.activePanel = panelId;
  localStorage.setItem('active_panel', panelId);
  document.querySelectorAll('.featurePanel').forEach(el=>el.classList.toggle('active', el.id === panelId));
  document.querySelectorAll('.navItem').forEach(el=>el.classList.toggle('active', el.dataset.panel === panelId));
}
async function refreshActive(){
  if(state.activePanel === 'bulkPanel') { await Promise.all([loadBulkStatus(), loadBulkTargets(false)]); return; }
  await load();
}
function bulkBaseBody(){
  const untilDate = $('bulkUntilDate').value;
  if(!untilDate) throw new Error('请选择限流截止日期');
  return {
    until_date: untilDate,
    timezone: $('bulkTimezone').value || 'Asia/Shanghai',
    limit: Number($('bulkLimit').value || 0),
    platform: $('bulkPlatform').value || 'openai',
    account_type: $('bulkAccountType').value || 'oauth',
    include_deleted: false,
  };
}
function bulkStartBody(){
  return {
    ...bulkBaseBody(),
    model: $('bulkModel').value || 'gpt-5.5',
    mode: 'default',
    concurrency: Number($('bulkConcurrency').value || 10),
    timeout: Number($('bulkTimeout').value || 240),
    no_backup: $('bulkNoBackup').checked,
  };
}
function fillSettings(s){
  $('enabled').checked = s.enabled;
  $('threshold').value = s.threshold_percent;
  $('interval').value = s.scan_interval_seconds;
  $('maxSleep').value = s.max_sleep_per_scan;
  $('includeOpenai').checked = s.include_openai;
  $('includeAnthropic').checked = s.include_anthropic;
  $('enabledStat').textContent = s.enabled ? '已启用' : '已关闭';
  $('thresholdStat').textContent = pct(s.threshold_percent);
  $('intervalStat').textContent = `${s.scan_interval_seconds || 0}s`;
  $('lastScanStat').textContent = fmt(s.last_scan_at);
  $('triggeredStat').textContent = `${s.last_scan_triggered || 0} / ${s.last_scan_scanned || 0}`;
  $('sleepingCountStat').textContent = s.sleeping_count ?? 0;
}
function updatePager(prefix, meta){
  const totalPages = meta?.total_pages || 1;
  const page = Math.min(meta?.page || 1, totalPages);
  $(`${prefix}Total`).textContent = `共 ${meta?.total || 0} 条`;
  $(`${prefix}PageInfo`).textContent = `第 ${page} / ${totalPages} 页，每页最多 ${meta?.page_size || PAGE_SIZE} 条`;
  $(`${prefix}Prev`).disabled = page <= 1;
  $(`${prefix}Next`).disabled = page >= totalPages;
}
function renderSleepingPage(pageData){
  const items = pageData.items || [];
  $('sleepingBody').innerHTML = items.length ? items.map(e=>`<tr><td>${e.account_id}</td><td>${esc(e.account_name)}</td><td>${esc(e.platform)}</td><td>${esc(e.window_name)}</td><td>${pct(e.utilization_percent)}</td><td>${fmt(e.reset_at)}</td></tr>`).join('') : '<tr><td colspan="6">暂无</td></tr>';
  updatePager('sleeping', pageData.meta || {total:0,page:1,page_size:PAGE_SIZE,total_pages:1});
}
function renderEventsPage(pageData){
  const items = pageData.items || [];
  $('eventsBody').innerHTML = items.length ? items.map(e=>`<tr><td>${fmt(e.created_at)}</td><td>${e.account_id}</td><td>${esc(e.account_name)}</td><td>${esc(e.platform)}</td><td>${esc(e.window_name)}</td><td>${pct(e.utilization_percent)}</td><td>${pct(e.threshold_percent)}</td><td>${fmt(e.reset_at)}</td></tr>`).join('') : '<tr><td colspan="8">暂无</td></tr>';
  updatePager('events', pageData.meta || {total:0,page:1,page_size:PAGE_SIZE,total_pages:1});
}
function renderBulkTargets(data){
  const items = data.items || [];
  state.bulkTargets = items;
  $('bulkTargetCount').textContent = data.target_count ?? items.length;
  const dateCounts = (data.date_counts || []).map(x=>`${x.limit_date}:${x.count}`).join('，') || '无';
  $('bulkTargetsTotal').textContent = `共 ${data.target_count ?? items.length} 条；日期分布：${dateCounts}`;
  $('bulkTargetsBody').innerHTML = items.length ? items.map(a=>`<tr><td>${a.id}</td><td>${esc(a.name)}</td><td>${esc(a.platform)} / ${esc(a.account_type)}</td><td>${esc(a.status)} / ${a.schedulable ? 'sched' : 'off'}</td><td>${esc(a.limited_at_local)}</td><td>${esc(a.reset_at_local)}</td></tr>`).join('') : '<tr><td colspan="6">暂无符合条件的限流账号</td></tr>';
}
function renderBulkStatus(s){
  $('bulkState').textContent = s.state || 'idle';
  $('bulkProgress').textContent = `${s.completed || 0} / ${s.target_count || 0}`;
  $('bulkOk').textContent = s.success_count || 0;
  $('bulkFail').textContent = s.failure_count || 0;
  $('bulkRemain').textContent = s.remaining_rate_limited_count ?? '-';
  if((s.target_count || 0) > 0) $('bulkTargetCount').textContent = s.target_count;
  if(s.state === 'failed') bulkMsg(s.message || '任务失败', true);
  else if(['starting','preparing','running'].includes(s.state)) bulkMsg('任务运行中…');
  else if(s.state === 'completed' && (s.target_count || 0) > 0) bulkMsg('任务已完成');
  const rows = (s.recent_results || []).slice().reverse();
  $('bulkResultsTotal').textContent = rows.length ? `最近 ${rows.length} 条` : '暂无';
  $('bulkRecentBody').innerHTML = rows.length ? rows.map(r=>`<tr><td>${r.account_id}</td><td>${esc(r.name)}</td><td>${esc(r.status)} / ${r.schedulable ? 'sched' : 'off'}</td><td>${esc(r.limited_at_local)}</td><td class="${r.ok ? 'okText' : 'badText'}">${r.ok ? '成功' : esc((r.error || '').slice(0, 180))}</td></tr>`).join('') : '<tr><td colspan="5">暂无任务结果</td></tr>';
  const running = ['starting','preparing','running'].includes(s.state);
  $('bulkStartBtn').disabled = running;
  $('bulkLoadTargetsBtn').disabled = running;
  if(running && !state.bulkTimer){ state.bulkTimer = setInterval(()=>loadBulkStatus().catch(e=>bulkMsg(e.message,true)), 2000); }
  if(!running && state.bulkTimer){ clearInterval(state.bulkTimer); state.bulkTimer = null; }
}
async function loadStatus(){ fillSettings(await api('api/status')); }
async function loadSleeping(){ renderSleepingPage(await api(`api/sleeping-accounts?page=${state.sleepingPage}&page_size=${PAGE_SIZE}`)); }
async function loadEvents(){ renderEventsPage(await api(`api/events?page=${state.eventsPage}&page_size=${PAGE_SIZE}`)); }
async function loadBulkStatus(){ renderBulkStatus(await api('api/bulk-test/status')); }
async function loadBulkTargets(showMessage=true){
  const data = await api('api/bulk-test/targets', { method:'POST', body: JSON.stringify(bulkBaseBody()) });
  renderBulkTargets(data);
  if(showMessage) bulkMsg(`已获取 ${data.target_count || 0} 个限流账号。`);
}
async function load(){ await loadStatus(); await Promise.all([loadSleeping(), loadEvents(), loadBulkStatus()]); }
async function save(){
  const body = {
    enabled: $('enabled').checked,
    threshold_percent: Number($('threshold').value),
    scan_interval_seconds: Number($('interval').value),
    max_sleep_per_scan: Number($('maxSleep').value),
    include_openai: $('includeOpenai').checked,
    include_anthropic: $('includeAnthropic').checked,
  };
  fillSettings(await api('api/settings', { method:'PUT', body: JSON.stringify(body) }));
  msg('配置已保存'); state.sleepingPage = 1; state.eventsPage = 1; await load();
}
async function scan(){
  const r = await api('api/scan-once', { method:'POST' });
  msg(`扫描完成：扫描 ${r.scanned} 个，触发 ${r.triggered} 个`);
  state.sleepingPage = 1; state.eventsPage = 1; await load();
}
async function startBulkTest(){
  const body = bulkStartBody();
  if($('bulkNoBackup').checked && !confirm('确认不创建备份表就执行真实批量测试？')) return;
  if(!state.bulkTargets.length && !confirm('当前页面还没有加载账号列表，是否按当前条件直接开始测试？')) return;
  renderBulkStatus(await api('api/bulk-test/start', { method:'POST', body: JSON.stringify(body) }));
}
$('refreshBtn').onclick = () => refreshActive().catch(e=>state.activePanel === 'bulkPanel' ? bulkMsg(e.message,true) : msg(e.message,true));
$('saveBtn').onclick = () => save().catch(e=>msg(e.message,true));
$('scanBtn').onclick = () => scan().catch(e=>msg(e.message,true));
$('bulkLoadTargetsBtn').onclick = () => loadBulkTargets(true).catch(e=>bulkMsg(e.message,true));
$('bulkStartBtn').onclick = () => startBulkTest().catch(e=>bulkMsg(e.message,true));
$('bulkRefreshBtn').onclick = () => loadBulkStatus().catch(e=>bulkMsg(e.message,true));
$('sleepingPrev').onclick = () => { if(state.sleepingPage > 1){ state.sleepingPage--; loadSleeping().catch(e=>msg(e.message,true)); } };
$('sleepingNext').onclick = () => { state.sleepingPage++; loadSleeping().catch(e=>{ state.sleepingPage--; msg(e.message,true); }); };
$('eventsPrev').onclick = () => { if(state.eventsPage > 1){ state.eventsPage--; loadEvents().catch(e=>msg(e.message,true)); } };
$('eventsNext').onclick = () => { state.eventsPage++; loadEvents().catch(e=>{ state.eventsPage--; msg(e.message,true); }); };
document.querySelectorAll('.navItem').forEach(btn=>btn.onclick = () => showPanel(btn.dataset.panel));
showPanel(state.activePanel);
$('bulkUntilDate').value = todayLocal();
load().catch(e=>msg(e.message,true));
