"""Built-in lightweight live dashboard HTML for Goldbach v3 (zero external CDN)."""

DASHBOARD_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Goldbach v3 — 独立形式化证明与拆题平台</title>
<style>
  :root { --bg:#0d1117; --card:#161b22; --bd:#30363d; --tx:#e6edf3; --mut:#8b949e; --ac:#58a6ff; --ok:#3fb950; --bad:#f85149; --warn:#d29922; }
  * { box-sizing:border-box; }
  body { margin:0; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif; background:var(--bg); color:var(--tx); }
  header { padding:18px 24px; border-bottom:1px solid var(--bd); display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:12px; }
  header h1 { margin:0; font-size:20px; }
  .pill { display:inline-block; padding:2px 9px; border-radius:12px; font-size:12px; border:1px solid var(--bd); color:var(--mut); }
  .pill.ok { color:var(--ok); border-color:var(--ok); }
  .pill.bad { color:var(--bad); border-color:var(--bad); }
  .pill.warn { color:var(--warn); border-color:var(--warn); }
  main { max-width:1280px; margin:0 auto; padding:20px 24px 48px; display:grid; gap:20px; }
  .kpis { display:grid; grid-template-columns:repeat(auto-fit,minmax(170px,1fr)); gap:12px; }
  .card { background:var(--card); border:1px solid var(--bd); border-radius:10px; padding:16px; }
  .kpi-num { font-size:26px; font-weight:700; margin-top:4px; }
  .kpi-label { font-size:12px; color:var(--mut); }
  h2 { margin:0 0 12px; font-size:15px; display:flex; justify-content:space-between; align-items:center; }
  table { width:100%; border-collapse:collapse; font-size:13px; }
  th, td { text-align:left; padding:8px 10px; border-bottom:1px solid var(--bd); vertical-align:top; }
  th { color:var(--mut); font-weight:600; }
  code { font-family:ui-monospace,SFMono-Regular,Consolas,monospace; font-size:12px; color:#a5d6ff; }
  .grid2 { display:grid; grid-template-columns:2fr 1fr; gap:20px; }
  @media (max-width:900px) { .grid2 { grid-template-columns:1fr; } }
  pre { background:#090c10; border:1px solid var(--bd); padding:12px; border-radius:8px; overflow:auto; font-size:12px; margin:8px 0 0; }
  a { color:var(--ac); text-decoration:none; }
  a:hover { text-decoration:underline; }
  select, input { background:#0d1117; color:var(--tx); border:1px solid var(--bd); border-radius:6px; padding:5px 8px; font-size:13px; }
</style>
</head>
<body>
<header>
  <div>
    <h1>Goldbach v3 <span class="pill ok">L3 Standalone</span></h1>
  </div>
  <div style="display:flex;gap:12px;align-items:center;font-size:13px;">
    <a href="/downloads/gb.py">下载交题工具 gb.py</a>
    <a href="/api/v1/policy">Policy JSON</a>
    <a href="/verified-imports.json">verified-imports.json</a>
    <a href="/health">Health</a>
  </div>
</header>
<main>
  <section class="kpis" id="kpis"></section>

  <section class="card">
    <h2>快速开始（零老服务依赖）</h2>
    <pre id="quickstart"></pre>
  </section>

  <div class="grid2">
    <section class="card">
      <h2>
        <span>开放题库</span>
        <span style="display:flex;gap:8px;">
          <select id="deskFilter"><option value="">全部研究台</option></select>
          <input id="qFilter" placeholder="搜索题号/命题..." />
        </span>
      </h2>
      <table>
        <thead><tr><th>题号 / 模块</th><th>分站</th><th>积分</th><th>状态</th></tr></thead>
        <tbody id="tasksBody"></tbody>
      </table>
    </section>

    <div style="display:grid;gap:20px;align-content:start;">
      <section class="card">
        <h2>在线算力节点 (Pull Worker)</h2>
        <table>
          <thead><tr><th>节点</th><th>槽位</th><th>能力</th><th>状态</th></tr></thead>
          <tbody id="workersBody"></tbody>
        </table>
      </section>
      <section class="card">
        <h2>排行榜</h2>
        <table>
          <thead><tr><th>贡献者</th><th>通过数</th><th>总分</th></tr></thead>
          <tbody id="rankBody"></tbody>
        </table>
      </section>
    </div>
  </div>

  <section class="card">
    <h2>最近交题记录</h2>
    <table>
      <thead><tr><th>提交 ID</th><th>题号</th><th>类型</th><th>贡献者 / 模型</th><th>状态</th><th>耗时</th></tr></thead>
      <tbody id="subsBody"></tbody>
    </table>
  </section>
</main>
<script>
const origin = location.origin;
document.getElementById('quickstart').textContent =
`curl -fsSLO ${origin}/downloads/gb.py
python3 gb.py login --url ${origin} --token <YOUR_API_TOKEN>
python3 gb.py tasks --ready
python3 gb.py submit <TASK_ID> path/to/Proof.lean --model gpt-5.4 --harness codex --wait`;

const esc = s => String(s ?? '').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const badge = st => {
  const cls = st==='accepted'||st==='proved'||st==='online' ? 'ok' : (st==='rejected'||st==='error'||st==='stale' ? 'bad' : 'warn');
  return `<span class="pill ${cls}">${esc(st)}</span>`;
};

async function loadAll() {
  const [ov, desks, workers, subs, ranks] = await Promise.all([
    fetch('/api/v1/overview').then(r=>r.json()),
    fetch('/api/v1/desks').then(r=>r.json()),
    fetch('/api/v1/workers').then(r=>r.json()),
    fetch('/api/v1/submissions?limit=20').then(r=>r.json()),
    fetch('/api/v1/rankings?limit=15').then(r=>r.json()),
  ]);

  document.getElementById('kpis').innerHTML = [
    ['开放题目', ov.tasks?.open || 0],
    ['已证题目', ov.tasks?.proved || 0],
    ['已验证模块', ov.verified_imports_count || 0],
    ['排队中作业', ov.jobs?.queued || 0],
    ['运行中作业', ov.jobs?.running || 0],
    ['在线算力节点', `${ov.workers_online || 0} / ${ov.workers_total || 0}`],
  ].map(([k,v]) => `<div class="card"><div class="kpi-label">${esc(k)}</div><div class="kpi-num">${esc(v)}</div></div>`).join('');

  const sel = document.getElementById('deskFilter');
  if (sel.options.length <= 1) {
    for (const d of (desks.desks || [])) {
      const opt = document.createElement('option');
      opt.value = d.slug;
      opt.textContent = `${d.title_zh} (${d.open_tasks || 0})`;
      sel.appendChild(opt);
    }
  }

  document.getElementById('workersBody').innerHTML = (workers.workers || []).map(w =>
    `<tr><td><code>${esc(w.worker_id)}</code></td><td>${w.slots_busy}/${w.slots_total}</td><td>${esc((w.capabilities||[]).join(','))}</td><td>${badge(w.status)}</td></tr>`
  ).join('') || '<tr><td colspan="4" style="color:var(--mut)">暂无算力节点连接</td></tr>';

  document.getElementById('rankBody').innerHTML = (ranks.rankings || []).map(r =>
    `<tr><td>${esc(r.handle)}</td><td>${r.accepted_count}</td><td><b>${r.points}</b></td></tr>`
  ).join('') || '<tr><td colspan="3" style="color:var(--mut)">暂无记录</td></tr>';

  document.getElementById('subsBody').innerHTML = (subs.submissions || []).map(s =>
    `<tr><td><code>${esc(s.id)}</code></td><td><code>${esc(s.task_id)}</code></td><td>${esc(s.kind)}</td><td>${esc(s.handle)} <span style="color:var(--mut)">${esc(s.model)}</span></td><td>${badge(s.state)}</td><td>${s.elapsed_ms ? (s.elapsed_ms/1000).toFixed(1)+'s' : '-'}</td></tr>`
  ).join('') || '<tr><td colspan="6" style="color:var(--mut)">暂无交题</td></tr>';

  await loadTasks();
}

async function loadTasks() {
  const desk = document.getElementById('deskFilter').value;
  const q = document.getElementById('qFilter').value.trim();
  const params = new URLSearchParams({limit: '30', status: 'open'});
  if (desk) params.set('desk', desk);
  if (q) params.set('q', q);
  const data = await fetch('/api/v1/tasks?' + params).then(r=>r.json());
  document.getElementById('tasksBody').innerHTML = (data.tasks || []).map(t =>
    `<tr><td><code>${esc(t.id)}</code><div style="color:var(--mut);font-size:11px;margin-top:2px;">${esc(t.module)}</div></td><td>${esc(t.desk)}</td><td><b>${t.points}</b></td><td>${badge(t.readiness)}</td></tr>`
  ).join('') || '<tr><td colspan="4" style="color:var(--mut)">无匹配题目</td></tr>';
}

document.getElementById('deskFilter').onchange = loadTasks;
document.getElementById('qFilter').oninput = () => { clearTimeout(window._t); window._t = setTimeout(loadTasks, 250); };
loadAll();
setInterval(loadAll, 15000);
</script>
</body>
</html>
"""
