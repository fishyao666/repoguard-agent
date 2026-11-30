const toast = document.querySelector('#toast');
const toastText = document.querySelector('#toastText');
let toastTimer;
function notify(message) {
  toastText.textContent = message;
  toast.classList.add('show');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => toast.classList.remove('show'), 4200);
}
async function api(url, options = {}) {
  const response = await fetch(url, { ...options, headers: { 'Content-Type': 'application/json', ...(options.headers || {}) } });
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || `API error ${response.status}`);
  return data;
}
const modal = document.querySelector('#modal');
document.querySelector('#newAnalysis').addEventListener('click', () => modal.classList.add('open'));
document.querySelector('#modalClose').addEventListener('click', () => modal.classList.remove('open'));
modal.addEventListener('click', e => { if (e.target === modal) modal.classList.remove('open'); });
document.querySelector('#toastClose').addEventListener('click', () => toast.classList.remove('show'));

const searchQuery = document.querySelector('#codeQuery');
if (searchQuery) {
  searchQuery.addEventListener('keydown', e => { if (e.key === 'Enter') document.querySelector('#runSearch').click(); });
  document.querySelector('#runSearch').addEventListener('click', async () => {
    const repo = localStorage.getItem('repoguard_repo_path');
    const query = searchQuery.value.trim();
    if (!repo) { notify('先新建一次分析以选择本机 Git 仓库'); return; }
    if (!query) { notify('请输入代码检索内容'); return; }
    const status = document.querySelector('#searchStatus');
    status.textContent = '正在检索…';
    try {
      const result = await api('/api/search', { method: 'POST', body: JSON.stringify({ repo, query, limit: 12 }) });
      status.textContent = `${result.length} 条结果`;
      document.querySelector('#searchResults').innerHTML = result.map(hit => `<button class="search-hit"><code>${esc(hit.path)} :: ${esc(hit.symbol)}</code><span>${hit.score.toFixed(3)}</span></button>`).join('') || '<span class="search-empty">没有匹配的索引片段</span>';
    } catch (error) { status.textContent = ''; notify(error.message); }
  });
}

document.querySelector('#startAnalysis').addEventListener('click', async () => {
  const repo = document.querySelector('#repoPath').value.trim();
  const base = document.querySelector('#baseRef').value.trim();
  const head = document.querySelector('#headRef').value.trim() || 'HEAD';
  if (!repo || !base) { notify('请填写本机仓库路径与 base 版本'); return; }
  const button = document.querySelector('#startAnalysis');
  button.disabled = true;
  button.innerHTML = '正在提交分析…';
  try {
    localStorage.setItem('repoguard_repo_path', repo);
    const job = await api('/api/analyze', { method: 'POST', body: JSON.stringify({ repo, base, head, run_tests: document.querySelector('#runTests').checked, docker: document.querySelector('#useDocker').checked }) });
    modal.classList.remove('open');
    notify('分析已启动：读取 Git diff、构建依赖影响并查找测试');
    pollJob(job.id);
  } catch (error) { notify(error.message); }
  finally { button.disabled = false; button.innerHTML = '开始分析 <span>→</span>'; }
});

async function pollJob(id) {
  for (let i = 0; i < 240; i++) {
    await new Promise(resolve => setTimeout(resolve, 1500));
    try {
      const job = await api(`/api/job/${id}`);
      if (job.status === 'completed') { notify('分析完成：审查报告已生成'); showReport(job.report); await loadHistory(); return; }
      if (job.status === 'failed') { notify(`分析失败：${job.error}`); return; }
    } catch (error) { notify(error.message); return; }
  }
  notify('分析仍在后台运行，可稍后刷新查看历史结果');
}

function esc(value) { return String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }
function showReport(r) {
  const riskColor = r.risk.level === 'high' ? 'high' : r.risk.level === 'medium' ? 'medium' : 'low';
  const findings = r.findings.map(f => `<article class="finding ${esc(f.severity)}"><div><span class="risk ${f.severity === 'high' ? 'high' : f.severity === 'medium' ? 'medium' : 'low'}"><i></i>${esc(f.category)}</span><b>${esc(f.title)}</b></div><ul>${f.evidence.map(e => `<li><code>${esc(typeof e === 'string' ? e : `${e.file || ''}${e.line ? ':'+e.line : ''} ${e.message || ''}`)}</code></li>`).join('')}</ul></article>`).join('');
  const files = r.files.map(f => `<div class="report-file"><code>${esc(f.path)}</code><span>${esc(f.status)}</span></div>`).join('');
  const runtimeTrace = r.tests.runtime_trace || {};
  const tests = r.tests.requested ? `<pre class="test-output">${esc(r.tests.output || '测试已执行')}</pre><p class="report-muted">执行器：${esc(r.tests.executor)} · ${r.tests.duration_s}s · ${r.tests.passed ? '通过' : '未通过'} · 运行时观测 ${runtimeTrace.edge_count || 0} 条函数边</p>` : `<p class="report-muted">未请求执行测试。可重新发起分析并显式勾选测试执行。</p>`;
  document.querySelector('#reportTitle').textContent = `审查报告 · ${r.repo_name}`;
  const gate = r.gate ? `<h3>质量门禁 · ${r.gate.passed ? '通过' : r.gate.blocked ? '阻断' : '待验证'}</h3>${r.gate.rules.map(rule => `<div class="report-file"><b>${esc(rule.name)}</b><span>${rule.passed === null ? '待验证' : rule.passed ? '通过' : '未通过'} · ${esc(rule.evidence)}</span></div>`).join('')}` : '';
  const graph = (r.call_graph?.edges || []).slice(0,30).map(edge => `<div class="report-file"><code>${esc(edge.from)}:${edge.line} → ${esc(edge.to)}</code><span>${esc(edge.confidence)} ${edge.inferred_type ? `· ${esc(edge.inferred_type)}` : ''}</span></div>`).join('') || '<p class="report-muted">未提取到静态调用边。</p>';
  const runtimeGraph = (r.call_graph?.runtime_edges || []).slice(0,40).map(edge => `<div class="report-file"><code>${esc(edge.from)}:${edge.line} ⇢ ${esc(edge.to)}:${edge.target_line}</code><span>实际执行 ${edge.count} 次</span></div>`).join('') || '<p class="report-muted">没有运行时边。显式执行测试后，会记录 Python 测试路径实际调用到的函数。</p>';
  const typeDiagnostics = [...(r.type_analysis?.python?.diagnostics || []), ...(r.type_analysis?.typescript?.diagnostics || [])].slice(0,40).map(d => `<div class="report-file"><code>${esc(d.file)}:${d.line}</code><span>${esc(d.severity || d.category || 'info')} · ${esc(d.message)}</span></div>`).join('') || '<p class="report-muted">本次没有项目级类型诊断，或目标仓库未安装相应工具链。</p>';
  const retrieval = (r.retrieval || []).map(hit => `<div class="report-file"><code>${esc(hit.path)} · ${esc(hit.symbol)}</code><span>score ${hit.score}</span></div>`).join('') || '<p class="report-muted">暂无相关检索结果。</p>';
  const llm = r.llm_review ? `<p class="report-muted">LLM：${esc(r.llm_review.status)} · ${esc(r.llm_review.model || '')} · ${esc(r.llm_review.summary || '')}</p>` : '';
  document.querySelector('#reportContent').innerHTML = `<div class="report-summary"><span class="risk ${riskColor}"><i></i>${esc(r.risk.level.toUpperCase())} · ${r.risk.score}/100</span><span>${esc(r.base)} → ${esc(r.head.slice(0,10))}</span><span>${r.summary.duration_s}s</span></div><button class="publish-status" data-report-id="${esc(r.id)}">发布 GitHub Commit Status <span>→</span></button><p class="report-muted">${esc(r.method)} · ${r.summary.changed_files} 个变更文件 · ${r.summary.dependent_files} 个潜在依赖 · ${r.summary.test_files} 个测试候选</p>${gate}<h3>发现与证据</h3>${findings || '<p class="report-muted">未发现静态规则命中的风险。此结果不等同于无缺陷。</p>'}${llm}<h3>静态调用图（${esc(r.call_graph?.typescript_semantics || 'Tree-sitter')}）</h3>${graph}<h3>运行时观测调用边</h3>${runtimeGraph}<h3>项目类型分析</h3><p class="report-muted">TypeScript: ${esc(r.type_analysis?.typescript?.status || 'n/a')} · Python: ${esc(r.type_analysis?.python?.status || 'n/a')}</p>${typeDiagnostics}<h3>相关代码检索</h3>${retrieval}<h3>变更文件</h3>${files}<h3>测试结果</h3>${tests}<details><summary>Git diff（前 30,000 字符）</summary><pre class="diff-output">${esc(r.patch)}</pre></details><h3>方法与边界</h3><ul class="limits">${r.limitations.map(x=>`<li>${esc(x)}</li>`).join('')}</ul>`;
  document.querySelector('#report').classList.add('open');
  document.querySelector('.publish-status').addEventListener('click', async e => { e.currentTarget.disabled = true; try { const result = await api(`/api/report/${r.id}/publish`, {method:'POST', body:'{}'}); notify(`GitHub Commit Status 已发布：${result.status}`); } catch (error) { notify(error.message); } finally { e.currentTarget.disabled = false; } });
}
document.querySelector('#reportClose').addEventListener('click', () => document.querySelector('#report').classList.remove('open'));
document.querySelector('#report').addEventListener('click', e => { if(e.target.id === 'report') e.currentTarget.classList.remove('open'); });

document.querySelector('#filterButton').addEventListener('click', () => document.querySelector('#filterBar').classList.toggle('hidden'));
document.querySelectorAll('.filter-chip').forEach(chip => chip.addEventListener('click', () => {
  document.querySelectorAll('.filter-chip').forEach(item => item.classList.remove('selected'));
  chip.classList.add('selected');
  const type = chip.dataset.filter;
  document.querySelectorAll('.analysis-row').forEach(row => {
    const risk = row.querySelector('.risk').classList.contains('high');
    const passed = row.querySelector('.status').classList.contains('passed');
    const attention = row.querySelector('.status').classList.contains('attention');
    row.hidden = type === 'high' ? !risk : type === 'passed' ? !passed : type === 'failed' ? !attention : false;
  });
}));
document.querySelectorAll('.analysis-row').forEach(row => row.addEventListener('click', () => {
  document.querySelectorAll('.analysis-row').forEach(item => item.classList.remove('selected-row'));
  row.classList.add('selected-row');
  if (row.dataset.report) showReport(JSON.parse(row.dataset.report));
  else if (row.dataset.reportId) api(`/api/report/${row.dataset.reportId}`).then(showReport).catch(e => notify(e.message));
  else notify('这是演示记录；新建分析可对本机 Git 仓库生成真实报告');
}));
document.querySelectorAll('.nav').forEach(item => item.addEventListener('click', () => {
  document.querySelectorAll('.nav').forEach(nav => nav.classList.remove('active'));
  item.classList.add('active');
  const label = item.textContent.trim();
  if (label.includes('仓库')) { modal.classList.add('open'); document.querySelector('#repoPath')?.focus(); return; }
  if (label.includes('分析任务')) { document.querySelector('.analysis-table')?.scrollIntoView({ behavior: 'smooth', block: 'start' }); return; }
  if (label.includes('测试报告')) {
    const first = document.querySelector('.live-row, .history-row');
    if (first) first.click(); else notify('还没有报告，请先新建一次分析');
    return;
  }
  window.scrollTo({ top: 0, behavior: 'smooth' });
}));
document.querySelectorAll('.gate-config,.sandbox-card button,.repo-meta .icon-btn,.panel-actions .more-button,.pagination button:not(:disabled),.user-profile,.workspace,.repo-select,.gate-on,.risk-foot b').forEach(el => el.addEventListener('click', () => notify('本地 API 提供完整分析能力，接口说明见 /docs')));

async function loadRuntimeConfig() {
  try {
    const cfg = await api('/api/config');
    const card = document.querySelector('.sandbox-card');
    if (!card) return;
    const tools = [cfg.docker_available && 'Docker', cfg.pyright_available && 'Pyright', cfg.node_available && 'Node'].filter(Boolean);
    card.querySelector('.sandbox-top span:last-child').textContent = tools.length ? '本地工具链就绪' : '基础分析可用';
    const detail = card.querySelector('p');
    if (detail) detail.innerHTML = `可用工具：${esc(tools.join(' · ') || '无')}<br>TypeScript：${esc(cfg.typescript_toolchain || '')}`;
  } catch (_) { /* offline preview */ }
}

async function loadHistory() {
  try {
    document.querySelectorAll('.empty-state').forEach(el => el.remove());
    const items = await api('/api/history');
    const container = document.querySelector('.analysis-table');
    const demoRows = [...container.querySelectorAll('.analysis-row')];
    if (items.length) {
      const head = container.querySelector('.table-head');
      demoRows.forEach(row => row.remove());
      const rowsHtml = items.slice(0, 12).map(item => {
        const risk = item.risk === 'high' ? 'high' : item.risk === 'medium' ? 'medium' : 'low';
        const summary = item.summary || {};
        const tests = item.tests || {};
        const testLabel = tests.requested ? (tests.passed ? '验证通过' : '需关注') : '待验证';
        const testState = tests.requested ? (tests.passed ? 'passed' : 'attention') : 'running';
        const fileCount = summary.changed_files || 0;
        const name = `${item.repo.split(/[\\/]/).pop()} · ${item.branch}`;
        return `<button class="analysis-row live-row" data-name="${esc(name)}" data-report-id="${esc(item.id)}"><span class="change-cell"><span class="file-icon py">RG</span><span><b>${esc(name)}</b><small><i class="branch-mini">⑂</i> ${esc(item.base)} → ${esc(item.head.slice(0,10))} <em>·</em> ${new Date(item.created_at).toLocaleString()}</small></span></span><span class="impact-cell"><b>${fileCount}</b> 个文件 <small>+${summary.changed_lines_added || 0} −${summary.changed_lines_deleted || 0}</small></span><span><span class="risk ${risk}"><i></i>${risk === 'high' ? '高风险' : risk === 'medium' ? '中风险' : '低风险'}</span></span><span class="test-cell"><span class="test-numbers">${tests.requested ? (tests.passed ? '通过' : '失败') : '—'}</span><span class="test-track"><i style="width:${tests.passed ? 100 : 0}%"></i></span></span><span><span class="status ${testState}"><i></i>${testLabel}</span></span><span class="row-arrow">→</span></button>`;
      }).join('');
      head.insertAdjacentHTML('afterend', rowsHtml);
      document.querySelectorAll('.live-row').forEach(row => row.addEventListener('click', () => api(`/api/report/${row.dataset.reportId}`).then(showReport).catch(e => notify(e.message))));
    } else {
      demoRows.forEach(row => row.remove());
      const head = container.querySelector('.table-head');
      head.insertAdjacentHTML('afterend', '<div class="empty-state">还没有本地分析记录。点击「新建分析」选择 Git 仓库开始。</div>');
    }
    const demo = [...container.querySelectorAll('.analysis-row')];
    let history = container.querySelector('.live-history');
    if (!history) { history = document.createElement('div'); history.className = 'live-history'; container.appendChild(history); }
    history.innerHTML = items.length ? `<div class="live-history-title">本地分析历史 <span>${items.length}</span></div>${items.map(item => `<button class="history-row" data-id="${esc(item.id)}"><span class="status-dot ${item.risk === 'high' ? 'orange' : 'green'}"></span><span><b>${esc(item.branch)}</b><small>${esc(item.repo)} · ${new Date(item.created_at).toLocaleString()}</small></span><span class="risk ${item.risk}"><i></i>${esc(item.risk)}</span><span>→</span></button>`).join('')}` : '';
    history.querySelectorAll('.history-row').forEach(button => button.addEventListener('click', () => api(`/api/report/${button.dataset.id}`).then(showReport).catch(e => notify(e.message))));
    const metrics = await api('/api/metrics');
    const statCards = document.querySelectorAll('.stat-card');
    if (statCards.length >= 4) {
      statCards[0].querySelector('.stat-main strong').textContent = metrics.week;
      statCards[0].querySelector('.stat-caption').innerHTML = `累计 <b>${metrics.total}</b> 次本地真实分析`;
      statCards[1].querySelector('.stat-main strong').textContent = String(metrics.high_risk).padStart(2, '0');
      statCards[1].querySelector('.stat-caption').innerHTML = `平均耗时 <b>${metrics.avg_duration_s}s</b>`;
      statCards[2].querySelector('.stat-main strong').innerHTML = `${metrics.gate_pass_rate}<span class="unit">%</span>`;
      statCards[2].querySelector('.stat-label').firstChild.textContent = '质量门禁通过率 ';
      statCards[2].querySelector('.stat-caption').innerHTML = '基于已保存的本地分析结果';
      statCards[3].querySelector('.stat-main strong').innerHTML = `${metrics.avg_duration_s}<span class="unit">s</span>`;
      statCards[3].querySelector('.stat-label').firstChild.textContent = '平均分析耗时 ';
      statCards[3].querySelector('.stat-caption').innerHTML = `${metrics.total} 项分析 · 真实本地数据`;
    }
    const riskItems = Object.entries(metrics.risk_distribution || {}).sort((a,b) => b[1]-a[1]).slice(0,4);
    const riskTotal = riskItems.reduce((sum, item) => sum + item[1], 0);
    const colors = ['#e77a72','#f0ae61','#7096ef','#cbd1da'];
    let cursor = 0;
    const stops = riskItems.map((item, i) => { const start = cursor; cursor += riskTotal ? item[1] / riskTotal * 100 : 0; return `${colors[i]} ${start}% ${cursor}%`; });
    const donut = document.querySelector('.donut');
    donut.style.background = riskTotal ? `conic-gradient(${stops.join(',')})` : '#edf0f3';
    donut.querySelector('b').textContent = riskTotal;
    const legend = document.querySelector('.legend');
    legend.innerHTML = riskItems.map((item, i) => `<div><i class="dot" style="background:${colors[i]}"></i><span>${esc(item[0])}</span><b>${item[1]}</b></div>`).join('') || '<div class="empty-risk">暂无真实风险记录</div>';
    // 侧边栏"最近分析"改接真实历史，不再显示硬编码演示记录。
    const recentButtons = [...document.querySelectorAll('.recent')];
    if (recentButtons.length) {
      recentButtons.forEach((button, i) => {
        const item = items[i];
        if (!item) { button.hidden = true; return; }
        button.hidden = false;
        const riskDot = button.querySelector('.status-dot');
        if (riskDot) riskDot.className = `status-dot ${item.risk === 'high' ? 'orange' : 'green'}`;
        const title = button.querySelector('b');
        const sub = button.querySelector('small');
        if (title) title.textContent = (item.repo || '').split(/[\\/]/).pop() + ' · ' + (item.branch || '');
        if (sub) sub.textContent = `${(item.summary?.changed_files || 0)} 个文件 · ${new Date(item.created_at).toLocaleString()}`;
        button.classList.toggle('selected', i === 0);
        button.onclick = () => api(`/api/report/${item.id}`).then(showReport).catch(e => notify(e.message));
      });
    }
    const repoName = localStorage.getItem('repoguard_repo_path');
    if (repoName) {
      const label = repoName.split(/[\\/]/).pop();
      document.querySelector('.repo-info b').innerHTML = `${esc(label)} <span class="private-tag">LOCAL</span>`;
      document.querySelector('.repo-info small').textContent = repoName;
    } else {
      document.querySelector('.repo-info b').innerHTML = '尚未选择仓库 <span class="private-tag">LOCAL</span>';
      document.querySelector('.repo-info small').textContent = '通过「新建分析」选择 Git 仓库';
    }
  } catch (_) { /* static preview also works when opened without the local server */ }
}
api('/api/health').then(() => { document.body.classList.add('api-online'); loadHistory(); loadRuntimeConfig(); }).catch(() => {
  document.querySelectorAll('.analysis-row').forEach(row => row.remove());
  const head = document.querySelector('.table-head');
  if (head) head.insertAdjacentHTML('afterend', '<div class="empty-state">本地 API 未连接。请按 README 启动 python server.py</div>');
  const stats = document.querySelectorAll('.stat-card .stat-main strong');
  if (stats.length >= 4) { stats[0].textContent = '0'; stats[1].textContent = '0'; stats[2].innerHTML = '0<span class="unit">%</span>'; stats[3].innerHTML = '0<span class="unit">s</span>'; }
});
