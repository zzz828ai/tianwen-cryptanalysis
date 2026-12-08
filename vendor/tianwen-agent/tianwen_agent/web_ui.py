"""Real-time Tianwen-Agent Web Console (zero external JS dependencies, pure stdlib HTTP server)."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from .coordinator import TianwenCoordinator
from .curriculum import get_active_stage, get_curriculum_stages
from .memory import MEMORY_BYTE_CAPS, STANDARD_INJECT_ORDER, has_structured_memory
from .store import TianwenStore


DASHBOARD_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Tianwen-Agent · 天问多智能体作战室</title>
<style>
:root {
  --bg: #0b0f17; --panel: #121826; --panel2: #182033; --border: #25314d;
  --text: #e6edf7; --muted: #8ea0bf; --accent: #4f9cff; --green: #2dd4bf;
  --amber: #f59e0b; --red: #f43f5e; --purple: #a78bfa; --cyan: #38bdf8;
}
* { box-sizing: border-box; }
body { margin: 0; font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "Segoe UI", sans-serif; background: var(--bg); color: var(--text); font-size: 14px; line-height: 1.5; }
header { display: flex; align-items: center; justify-content: space-between; padding: 12px 20px; background: var(--panel); border-bottom: 1px solid var(--border); position: sticky; top: 0; z-index: 20; gap: 12px; flex-wrap: wrap; }
.brand { display: flex; align-items: center; gap: 10px; font-weight: 700; font-size: 16px; letter-spacing: 0.3px; }
.brand span.sub { color: var(--muted); font-weight: 400; font-size: 12px; }
select, input, textarea, button { background: var(--panel2); color: var(--text); border: 1px solid var(--border); border-radius: 7px; padding: 6px 10px; font-size: 13px; font-family: inherit; }
button { cursor: pointer; font-weight: 600; transition: 0.15s; }
button:hover { border-color: var(--accent); background: #1e2942; }
button.primary { background: #1d4ed8; border-color: #2563eb; }
button.primary:hover { background: #2563eb; }
button.danger { background: #7f1d1d; border-color: #b91c1c; }
.metrics { display: flex; gap: 10px; flex-wrap: wrap; align-items: center; }
.pill { padding: 4px 10px; border-radius: 999px; background: var(--panel2); border: 1px solid var(--border); font-size: 12px; color: var(--muted); }
.pill b { color: var(--text); }
.pill.ok { border-color: var(--green); color: var(--green); }
.pill.run { border-color: var(--accent); color: var(--cyan); }
.pill.warn { border-color: var(--amber); color: var(--amber); }
.layout { display: grid; grid-template-columns: 310px 1fr; gap: 14px; padding: 14px 18px; max-width: 1700px; margin: 0 auto; }
@media (max-width: 980px) { .layout { grid-template-columns: 1fr; } }
.card { background: var(--panel); border: 1px solid var(--border); border-radius: 10px; padding: 12px 14px; }
.card h3 { margin: 0 0 10px; font-size: 13px; text-transform: uppercase; letter-spacing: 0.6px; color: var(--muted); display: flex; justify-content: space-between; align-items: center; }
.agent { border: 1px solid var(--border); background: var(--panel2); border-radius: 8px; padding: 9px 10px; margin-bottom: 8px; }
.agent-head { display: flex; justify-content: space-between; align-items: center; margin-bottom: 4px; }
.agent-name { font-weight: 700; color: var(--cyan); }
.badge { font-size: 11px; padding: 2px 7px; border-radius: 999px; font-weight: 600; }
.badge.working { background: rgba(56,189,248,0.18); color: var(--cyan); border: 1px solid rgba(56,189,248,0.45); }
.badge.waiting { background: rgba(142,160,191,0.12); color: var(--muted); border: 1px solid var(--border); }
.badge.killed { background: rgba(244,63,94,0.12); color: var(--red); border: 1px solid rgba(244,63,94,0.35); }
.agent.killed { opacity: 0.6; }
.agent-meta { font-size: 11.5px; color: var(--muted); display: flex; gap: 8px; flex-wrap: wrap; }
.agent-act { font-size: 11.5px; color: var(--amber); margin-top: 4px; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.tabs { display: flex; gap: 6px; border-bottom: 1px solid var(--border); padding-bottom: 10px; margin-bottom: 12px; flex-wrap: wrap; }
.tab { padding: 6px 12px; border-radius: 7px; background: transparent; border: 1px solid transparent; color: var(--muted); }
.tab.active { background: var(--panel2); border-color: var(--accent); color: var(--text); }
.board-list { max-height: 62vh; overflow-y: auto; display: flex; flex-direction: column; gap: 10px; padding-right: 4px; }
.post { background: var(--panel2); border: 1px solid var(--border); border-left: 3px solid var(--accent); border-radius: 8px; padding: 10px 12px; }
.post.breakthrough { border-left-color: var(--green); }
.post.redteam { border-left-color: var(--red); }
.post.audit { border-left-color: var(--purple); }
.post.bridge { border-left-color: var(--amber); }
.post-head { display: flex; justify-content: space-between; align-items: center; gap: 8px; margin-bottom: 6px; font-size: 12px; color: var(--muted); flex-wrap: wrap; }
.post-author { font-weight: 700; color: var(--text); }
.mention { color: var(--amber); background: rgba(245,158,11,0.12); padding: 1px 5px; border-radius: 4px; font-family: ui-monospace, monospace; font-size: 11.5px; }
.post-body { white-space: pre-wrap; word-break: break-word; font-size: 13px; color: #dbe5f4; font-family: -apple-system, BlinkMacSystemFont, sans-serif; }
pre.doc { white-space: pre-wrap; word-break: break-word; background: #0d1320; border: 1px solid var(--border); border-radius: 8px; padding: 12px; max-height: 68vh; overflow: auto; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12.5px; color: #d8e4f5; }
.composer { margin-top: 12px; display: flex; flex-direction: column; gap: 8px; border-top: 1px solid var(--border); padding-top: 10px; }
.composer-bar { display: flex; gap: 6px; flex-wrap: wrap; align-items: center; }
textarea { width: 100%; min-height: 66px; resize: vertical; }
table { width: 100%; border-collapse: collapse; font-size: 12px; }
th, td { text-align: left; padding: 6px 8px; border-bottom: 1px solid var(--border); font-family: ui-monospace, monospace; }
th { color: var(--muted); }
.file-row { display: flex; justify-content: space-between; padding: 4px 8px; border-radius: 5px; cursor: pointer; font-family: ui-monospace, monospace; font-size: 12px; }
.file-row:hover { background: var(--panel2); color: var(--cyan); }
.ov-goal { background: linear-gradient(135deg, rgba(79,156,255,0.12), rgba(45,212,191,0.07)); border: 1px solid rgba(79,156,255,0.35); border-radius: 10px; padding: 12px 15px; margin-bottom: 12px; }
.ov-goal-title { font-size: 16px; font-weight: 700; color: var(--text); margin-bottom: 3px; }
.ov-goal-line { font-size: 13px; color: #b8c7e0; }
.ov-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(320px, 1fr)); gap: 12px; margin-bottom: 14px; }
.ov-thread { background: var(--panel2); border: 1px solid var(--border); border-radius: 9px; padding: 11px 13px; display: flex; flex-direction: column; gap: 8px; }
.ov-thread.retired { opacity: 0.65; border-style: dashed; }
.ov-thread-head { display: flex; justify-content: space-between; align-items: flex-start; gap: 8px; }
.ov-thread-title { font-weight: 700; font-size: 14px; color: var(--text); }
.ov-thread-goal { font-size: 12px; color: var(--muted); }
.ov-member { background: rgba(11,15,23,0.55); border: 1px solid var(--border); border-radius: 7px; padding: 6px 9px; font-size: 12px; }
.ov-signal { border-top: 1px solid var(--border); padding-top: 7px; font-size: 12px; color: #cbd8ee; }
.ov-timeline { display: flex; flex-direction: column; gap: 7px; }
.ov-tl-item { background: var(--panel2); border: 1px solid var(--border); border-left: 3px solid var(--green); border-radius: 7px; padding: 7px 11px; font-size: 12.5px; }
</style>
</head>
<body>
<header>
  <div class="brand">
    <span>天问 · Tianwen-Agent</span>
    <span class="sub">Dynamic Lead-Orchestrated Research Console</span>
  </div>
  <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;">
    <select id="campSelect"></select>
    <button id="btnPause">Pause / Resume</button>
    <button id="btnBudget">+200 Calls</button>
  </div>
  <div class="metrics" id="metricsBar"></div>
</header>

<div class="layout">
  <aside>
    <div class="card">
      <h3>Specialists <span id="rosterSummary"></span></h3>
      <div id="rosterList"></div>
    </div>
  </aside>

  <main class="card">
    <div class="tabs">
      <button class="tab active" data-tab="overview">Overview</button>
      <button class="tab" data-tab="board">Message Board</button>
      <button class="tab" data-tab="cards">Structured Memory</button>
      <button class="tab" data-tab="summary">CAMPAIGN_SUMMARY</button>
      <button class="tab" data-tab="oracle">Oracle Receipts</button>
      <button class="tab" data-tab="files">Workspace Files</button>
      <button class="tab" data-tab="llm">LLM Ledger</button>
    </div>

    <div id="tab-overview">
      <div id="overviewContent"></div>
    </div>

    <div id="tab-board" style="display:none;">
      <div class="board-list" id="boardList"></div>
      <div class="composer">
        <div class="composer-bar" id="quickMentions">
          <span style="color:var(--muted);font-size:12px;">Quick @mention:</span>
          <button type="button" onclick="insertTag('@all ')">@all</button>
        </div>
        <textarea id="postInput" placeholder="Post operator guidance or Red-Team override directly to the board (e.g. @all ...)"></textarea>
        <div style="display:flex;justify-content:flex-end;">
          <button class="primary" id="btnPost">Post & Wake Mentioned Specialists</button>
        </div>
      </div>
    </div>

    <div id="tab-cards" style="display:none;"><pre class="doc" id="cardsDoc"></pre></div>
    <div id="tab-summary" style="display:none;"><pre class="doc" id="summaryDoc"></pre></div>
    <div id="tab-oracle" style="display:none;"><div id="oracleList"></div></div>
    <div id="tab-files" style="display:none;">
      <div style="display:grid;grid-template-columns:280px 1fr;gap:10px;">
        <div id="fileList" style="max-height:66vh;overflow:auto;border:1px solid var(--border);border-radius:8px;padding:6px;"></div>
        <pre class="doc" id="filePreview">Select a file on the left to inspect its contents.</pre>
      </div>
    </div>
    <div id="tab-llm" style="display:none;"><div style="max-height:68vh;overflow:auto;" id="llmTable"></div></div>
  </main>
</div>

<script>
let currentCamp = null;
let currentTab = 'overview';
let lastBoardSeq = -1;
let lastBoardCamp = null;
let refreshing = false;

function esc(s) {
  return String(s ?? '').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
}
function fmtTs(ts) {
  if (!ts) return '';
  return new Date(ts * 1000).toLocaleTimeString();
}
function insertTag(tag) {
  const el = document.getElementById('postInput');
  el.value = tag + el.value;
  el.focus();
}

document.querySelectorAll('.tab').forEach(btn => {
  btn.addEventListener('click', () => {
    currentTab = btn.dataset.tab;
    document.querySelectorAll('.tab').forEach(b => b.classList.toggle('active', b === btn));
    ['overview','board','cards','summary','oracle','files','llm'].forEach(t => {
      document.getElementById('tab-' + t).style.display = (t === currentTab) ? 'block' : 'none';
    });
  });
});

async function fetchJson(url, opts) {
  const r = await fetch(url, opts);
  return await r.json();
}

async function loadCampaignList() {
  const data = await fetchJson('/api/campaigns');
  const sel = document.getElementById('campSelect');
  const prev = currentCamp || sel.value;
  sel.innerHTML = '';
  const campaigns = data.campaigns || [];
  for (const c of campaigns) {
    const opt = document.createElement('option');
    opt.value = c.id;
    opt.textContent = `${c.id} [${c.status}] (${c.used_model_calls}/${c.max_model_calls})`;
    sel.appendChild(opt);
  }
  const prevObj = campaigns.find(c => c.id === prev);
  const newestRunning = campaigns.find(c => c.status === 'running');
  if (!currentCamp && newestRunning) {
    sel.value = newestRunning.id;
  } else if (newestRunning && prevObj && prevObj.status !== 'running') {
    sel.value = newestRunning.id;
  } else if (prev && [...sel.options].some(o => o.value === prev)) {
    sel.value = prev;
  } else if (sel.options.length > 0) {
    sel.value = sel.options[0].value;
  }
  currentCamp = sel.value || null;
}

document.getElementById('campSelect').addEventListener('change', e => {
  currentCamp = e.target.value;
  lastBoardSeq = -1;
  lastBoardCamp = null;
  refreshState();
});

document.getElementById('btnPause').addEventListener('click', async () => {
  if (!currentCamp) return;
  await fetchJson(`/api/campaign/${currentCamp}/toggle_pause`, {method: 'POST'});
  refreshState();
});

document.getElementById('btnBudget').addEventListener('click', async () => {
  if (!currentCamp) return;
  await fetchJson(`/api/campaign/${currentCamp}/add_budget`, {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({add_model_calls: 200, add_tool_calls: 800})
  });
  refreshState();
});

document.getElementById('btnPost').addEventListener('click', async () => {
  if (!currentCamp) return;
  const el = document.getElementById('postInput');
  const text = el.value.trim();
  if (!text) return;
  await fetchJson(`/api/campaign/${currentCamp}/post`, {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({text})
  });
  el.value = '';
  refreshState();
});

async function openFile(rel) {
  if (!currentCamp) return;
  const data = await fetchJson(`/api/campaign/${currentCamp}/file?path=${encodeURIComponent(rel)}`);
  document.getElementById('filePreview').textContent = data.content || data.error || '';
}

async function refreshState() {
  if (refreshing) return;
  refreshing = true;
  try {
  await loadCampaignList();
  if (!currentCamp) return;
  const d = await fetchJson(`/api/campaign/${currentCamp}`);
  if (!d.campaign) return;
  const c = d.campaign;
  const kv = c.total_prompt_tokens > 0 ? ((100 * c.total_cached_tokens) / c.total_prompt_tokens).toFixed(1) + '%' : '0.0%';
  const stClass = c.oracle_passed > 0 ? 'ok' : (c.paused ? 'warn' : (c.status === 'running' ? 'run' : ''));
  const boardTotal = d.board_total ?? (d.board || []).length;
  const stagePill = d.active_stage
    ? `<span class="pill run">Stage: <b>${esc(d.active_stage.id)} (${d.active_stage.index + 1}/${d.active_stage.total})</b></span>`
    : '';
  document.getElementById('metricsBar').innerHTML = `
    <span class="pill ${stClass}">Status: <b>${esc(c.paused ? 'PAUSED' : c.status)}</b></span>
    ${stagePill}
    <span class="pill">Calls: <b>${c.used_model_calls}/${c.max_model_calls}</b></span>
    <span class="pill">Tools: <b>${c.used_tool_calls}/${c.max_tool_calls}</b></span>
    <span class="pill">Board: <b>#${boardTotal}</b></span>
    <span class="pill">KV Cache: <b>${kv}</b></span>
    <span class="pill ${c.oracle_passed > 0 ? 'ok' : ''}">Oracle OK!: <b>${c.oracle_passed}</b></span>
  `;

  // Roster
  const agents = d.agents || [];
  const working = agents.filter(a => a.state === 'working').length;
  const activeCnt = agents.filter(a => a.state !== 'killed').length;
  document.getElementById('rosterSummary').textContent = `${working} working / ${activeCnt} active (${agents.length} total)`;
  document.getElementById('quickMentions').innerHTML =
    `<span style="color:var(--muted);font-size:12px;">Quick @mention:</span>` +
    `<button type="button" onclick="insertTag('@all ')">@all</button>` +
    agents.filter(a => a.state !== 'killed').map(a => `<button type="button" onclick="insertTag('@${esc(a.name)} ')">@${esc(a.name)}</button>`).join('');
  const modelMap = d.agent_models || {};
  document.getElementById('rosterList').innerHTML = agents.map(a => {
    const akv = a.prompt_tokens > 0 ? ((100 * a.cached_tokens) / a.prompt_tokens).toFixed(0) + '%' : '—';
    const mdl = modelMap[a.name] || '';
    const isHetero = mdl && d.default_model && mdl !== d.default_model;
    const mdlTag = mdl
      ? `<span class="badge" style="background:${isHetero ? 'rgba(167,139,250,0.2)' : 'rgba(142,160,191,0.1)'};color:${isHetero ? 'var(--purple)' : 'var(--muted)'};border:1px solid ${isHetero ? 'rgba(167,139,250,0.45)' : 'var(--border)'};">${esc(mdl)}</span>`
      : '';
    const iso = a.isolation_mode && a.isolation_mode !== 'standard'
      ? `<span class="badge" style="background:rgba(45,212,191,0.12);color:var(--green);border:1px solid rgba(45,212,191,0.35);">${esc(a.isolation_mode)}</span>`
      : '';
    const rtitle = a.role_title ? `<div style="font-size:11.5px;color:#b8c7e0;margin-bottom:3px;">${esc(a.role_title)}</div>` : '';
    const stCls = a.state === 'working' ? 'working' : (a.state === 'killed' ? 'killed' : 'waiting');
    return `
      <div class="agent ${a.state === 'killed' ? 'killed' : ''}">
        <div class="agent-head">
          <span class="agent-name">@${esc(a.name)} ${mdlTag} ${iso}</span>
          <span class="badge ${stCls}">${esc(a.state)}</span>
        </div>
        ${rtitle}
        <div class="agent-meta">
          <span>wakes: ${a.wake_count}</span>
          <span>calls: ${a.total_llm_calls}</span>
          <span>tools: ${a.total_tool_calls}</span>
          <span>kv: ${akv}</span>
        </div>
        <div class="agent-act" title="${esc(a.current_activity)}">${esc(a.current_activity || 'idle')}</div>
        ${a.last_error ? `<div style="color:var(--red);font-size:11px;margin-top:3px;">${esc(a.last_error)}</div>` : ''}
      </div>
    `;
  }).join('');

  // Board (only re-render when new posts arrive or campaign changes, so reading/selecting text doesn't jump)
  const msgs = d.board || [];
  const newestSeq = msgs.length > 0 ? msgs[msgs.length - 1].seq : 0;
  if (newestSeq !== lastBoardSeq || currentCamp !== lastBoardCamp) {
    const bl = document.getElementById('boardList');
    const nearBottom = bl.scrollHeight - bl.scrollTop - bl.clientHeight < 100;
    const omitted = msgs.length > 0 ? (msgs[0].seq - 1) : 0;
    const banner = omitted > 0
      ? `<div style="color:var(--muted);font-size:12px;text-align:center;padding:4px 0;">Showing latest ${msgs.length} posts (#${msgs[0].seq}–#${newestSeq} of #${boardTotal})</div>`
      : '';
    bl.innerHTML = banner + msgs.map(m => `
      <div class="post ${esc(m.kind || 'update')}">
        <div class="post-head">
          <div>
            <b>#${m.seq}</b> <span class="post-author">@${esc(m.author)}</span>
            <span class="pill" style="padding:1px 6px;font-size:11px;">${esc(m.kind)}</span>
            ${(m.mentions || []).map(x => `<span class="mention">@${esc(x)}</span>`).join(' ')}
          </div>
          <span>${fmtTs(m.created_at)}</span>
        </div>
        <div class="post-body">${esc(m.body)}</div>
      </div>
    `).join('');
    if (lastBoardSeq < 0 || currentCamp !== lastBoardCamp || nearBottom) {
      bl.scrollTop = bl.scrollHeight;
    }
    lastBoardSeq = newestSeq;
    lastBoardCamp = currentCamp;
  }

  // Docs (4-layer structured memory)
  if (d.structured_memory && d.structured_memory.length > 0) {
    document.getElementById('cardsDoc').textContent = d.structured_memory.map(m =>
      `==================== ${m.path} (${m.bytes}/${m.cap} bytes) ====================\n${m.content}`
    ).join('\n\n');
  } else {
    document.getElementById('cardsDoc').textContent = '(empty)';
  }
  document.getElementById('summaryDoc').textContent = d.campaign_summary || '(empty)';

  // Live Overview (built from shared/plan.json + live agent states + board + Oracle receipts; zero narrator cost)
  const agentByName = Object.fromEntries(agents.map(a => [a.name, a]));
  const recs = d.oracle_receipts || [];
  const passedAgents = new Set(recs.filter(r => r.passed).map(r => r.agent_name));
  const plan = d.plan || null;
  const goalTitle = (plan && plan.goal && plan.goal.title) ? plan.goal.title : c.title;
  const goalLine = (plan && plan.goal && plan.goal.line)
    ? plan.goal.line
    : (d.active_stage ? `Active curriculum stage: ${d.active_stage.label} (${d.active_stage.index + 1}/${d.active_stage.total})` : 'Live status, latest signals, and certified Oracle witnesses aggregated automatically.');
  const taskMap = (plan && plan.tasks) || {};

  let threads = [];
  if (plan && Array.isArray(plan.threads) && plan.threads.length > 0) {
    threads = plan.threads.map(t => ({id: t.id || t.title, title: t.title || 'Thread', goal: t.goal || '', tasks: Array.isArray(t.tasks) ? t.tasks : []}));
    const covered = new Set(threads.flatMap(t => t.tasks));
    const extras = agents.filter(a => a.role !== 'lead' && !covered.has(a.name)).map(a => a.name);
    if (extras.length > 0) {
      threads.push({id: 't-unassigned', title: 'Newly Spawned / Auxiliary', goal: 'Subagents spawned outside current plan.json threads.', tasks: extras});
    }
  } else {
    const nonLead = agents.filter(a => a.role !== 'lead');
    const verifiers = nonLead.filter(a => a.isolation_mode === 'zero_import').map(a => a.name);
    const cleanRooms = nonLead.filter(a => a.isolation_mode === 'clean_room').map(a => a.name);
    const explorers = nonLead.filter(a => !verifiers.includes(a.name) && !cleanRooms.includes(a.name)).map(a => a.name);
    if (explorers.length) threads.push({id: 'auto-exp', title: 'Research & Solver Co-Design', goal: 'Mathematical modeling, solver co-design, and witness construction.', tasks: explorers});
    if (cleanRooms.length) threads.push({id: 'auto-cr', title: 'Clean-Room Exploration', goal: 'Unanchored assumption inversion and orthogonal formulations.', tasks: cleanRooms});
    if (verifiers.length) threads.push({id: 'auto-ver', title: 'Independent Verification', goal: 'Double-blind reference checks and complexity auditing.', tasks: verifiers});
  }

  const threadCardsHtml = threads.map(th => {
    const members = th.tasks.map(n => agentByName[n] || {name: n, state: 'waiting', role_title: ''});
    const anyPassed = members.some(m => passedAgents.has(m.name));
    const anyWorking = members.some(m => m.state === 'working');
    const allKilled = members.length > 0 && members.every(m => m.state === 'killed');
    const thBadge = anyPassed
      ? `<span class="badge" style="background:rgba(45,212,191,0.18);color:var(--green);border:1px solid var(--green);">ORACLE OK!</span>`
      : (anyWorking
        ? `<span class="badge working">WORKING</span>`
        : (allKilled ? `<span class="badge killed">RETIRED</span>` : `<span class="badge waiting">WAITING</span>`));
    const memberSet = new Set(th.tasks);
    const latestPost = [...msgs].reverse().find(m => memberSet.has(m.author));
    const membersHtml = members.map(m => {
      const mCls = m.state === 'working' ? 'working' : (m.state === 'killed' ? 'killed' : 'waiting');
      const taskDesc = taskMap[m.name] || m.role_title || m.role || '';
      const mdl = modelMap[m.name] ? `<span style="color:var(--purple);font-size:11px;">[${esc(modelMap[m.name])}]</span>` : '';
      const iso = (m.isolation_mode && m.isolation_mode !== 'standard') ? `<span style="color:var(--green);font-size:11px;">(${esc(m.isolation_mode)})</span>` : '';
      return `
        <div class="ov-member">
          <div style="display:flex;justify-content:space-between;align-items:center;gap:6px;">
            <span><b style="color:var(--cyan);">@${esc(m.name)}</b> ${mdl} ${iso}</span>
            <span class="badge ${mCls}">${esc(m.state || 'waiting')}</span>
          </div>
          ${taskDesc ? `<div style="color:#dbe5f4;margin-top:2px;">${esc(taskDesc)}</div>` : ''}
          ${m.current_activity && m.current_activity !== 'idle' ? `<div style="color:var(--amber);font-family:ui-monospace,monospace;font-size:11px;margin-top:2px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${esc(m.current_activity)}</div>` : ''}
        </div>
      `;
    }).join('');
    const signalHtml = latestPost
      ? `<div class="ov-signal"><span style="color:var(--muted);">#${latestPost.seq} @${esc(latestPost.author)} [${esc(latestPost.kind)}] (${fmtTs(latestPost.created_at)}):</span> ${esc(latestPost.body.replace(/\s+/g, ' ').slice(0, 180))}${latestPost.body.length > 180 ? '…' : ''}</div>`
      : `<div class="ov-signal" style="color:var(--muted);">No board posts from this thread yet.</div>`;
    return `
      <div class="ov-thread ${allKilled ? 'retired' : ''}">
        <div class="ov-thread-head">
          <div>
            <div class="ov-thread-title">${esc(th.title)}</div>
            ${th.goal ? `<div class="ov-thread-goal">${esc(th.goal)}</div>` : ''}
          </div>
          ${thBadge}
        </div>
        ${membersHtml}
        ${signalHtml}
      </div>
    `;
  }).join('');

  const milestones = [
    ...recs.filter(r => r.passed).map(r => ({
      ts: r.created_at || 0,
      label: `Oracle Receipt #${r.id} PASSED OK!`,
      who: r.agent_name,
      detail: JSON.stringify(r.witness || {}).slice(0, 160),
      color: 'var(--green)'
    })),
    ...msgs.filter(m => m.kind === 'breakthrough' || m.kind === 'bridge').slice(-6).map(m => ({
      ts: m.created_at || 0,
      label: `Board #${m.seq} [${m.kind}]`,
      who: m.author,
      detail: m.body.replace(/\s+/g, ' ').slice(0, 180),
      color: m.kind === 'breakthrough' ? 'var(--green)' : 'var(--amber)'
    }))
  ].sort((a, b) => b.ts - a.ts).slice(0, 8);

  const timelineHtml = milestones.length === 0
    ? `<div style="color:var(--muted);font-size:12.5px;">No certified Oracle witnesses or breakthrough milestones recorded yet.</div>`
    : `<div class="ov-timeline">${milestones.map(ms => `
        <div class="ov-tl-item" style="border-left-color:${ms.color};">
          <div style="display:flex;justify-content:space-between;color:var(--muted);font-size:11.5px;margin-bottom:2px;">
            <span><b style="color:var(--text);">${esc(ms.label)}</b> · @${esc(ms.who)}</span>
            <span>${fmtTs(ms.ts)}</span>
          </div>
          <div style="color:#dbe5f4;">${esc(ms.detail)}</div>
        </div>
      `).join('')}</div>`;

  document.getElementById('overviewContent').innerHTML = `
    <div class="ov-goal">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
        <div class="ov-goal-title">${esc(goalTitle)}</div>
        <span style="font-size:11.5px;color:var(--muted);">${plan ? 'Source: shared/plan.json + live DB' : 'Auto-grouped (awaiting shared/plan.json)'}</span>
      </div>
      <div class="ov-goal-line">${esc(goalLine)}</div>
    </div>
    <h3 style="margin:6px 0 8px;">Outcome Threads (${threads.length})</h3>
    <div class="ov-grid">${threadCardsHtml || '<div style="color:var(--muted);">No specialists spawned yet.</div>'}</div>
    <h3 style="margin:8px 0 8px;">Certified Witnesses &amp; Breakthrough Timeline</h3>
    ${timelineHtml}
  `;

  // Oracle receipts
  document.getElementById('oracleList').innerHTML = recs.length === 0
    ? '<p style="color:var(--muted);">No oracle submissions yet.</p>'
    : recs.map(r => `
      <div class="post ${r.passed ? 'breakthrough' : 'redteam'}" style="margin-bottom:8px;">
        <div class="post-head">
          <span><b>Receipt #${r.id}</b> by <b>@${esc(r.agent_name)}</b> — ${r.passed ? 'PASSED OK!' : 'FAIL'}</span>
          <span>${fmtTs(r.created_at)}</span>
        </div>
        <pre class="doc" style="max-height:220px;">${esc(JSON.stringify({witness: r.witness, result: r.result}, null, 2))}</pre>
      </div>
    `).join('');

  // Files
  document.getElementById('fileList').innerHTML = (d.files || []).map(f =>
    `<div class="file-row" onclick="openFile('${esc(f.path)}')"><span>${esc(f.path)}</span><span style="color:var(--muted)">${f.size}B</span></div>`
  ).join('');

  // LLM Ledger
  const calls = d.llm_calls || [];
  document.getElementById('llmTable').innerHTML = `
    <table>
      <thead><tr><th>ID</th><th>Agent</th><th>Model</th><th>W#T</th><th>Effort</th><th>Status</th><th>HTTP</th><th>Prompt</th><th>Cached</th><th>Out</th><th>Sec</th><th>Error</th></tr></thead>
      <tbody>
        ${calls.map(x => `
          <tr>
            <td>${x.id}</td>
            <td>@${esc(x.agent_name)}</td>
            <td>${esc(x.model || '')}</td>
            <td>w${x.wake_num}t${x.turn_num}</td>
            <td>${esc(x.reasoning_effort)}</td>
            <td style="color:${x.status==='ok'?'var(--green)':(x.status==='uncertain'?'var(--amber)':'var(--red)')}">${esc(x.status)}</td>
            <td>${esc(x.http_version)}</td>
            <td>${x.prompt_tokens}</td>
            <td>${x.cached_tokens}</td>
            <td>${x.completion_tokens}</td>
            <td>${Number(x.elapsed_sec||0).toFixed(1)}</td>
            <td style="color:var(--red)">${esc((x.error||'').slice(0,80))}</td>
          </tr>
        `).join('')}
      </tbody>
    </table>
  `;
  } catch (err) {
    console.error('refreshState error:', err);
  } finally {
    refreshing = false;
  }
}

refreshState();
setInterval(refreshState, 2500);
</script>
</body>
</html>
"""


def _list_workspace_files(ws_dir: Path) -> list[dict[str, Any]]:
    if not ws_dir.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for p in sorted(ws_dir.rglob("*")):
        if not p.is_file():
            continue
        if any(part.startswith(".") or part == "__pycache__" for part in p.relative_to(ws_dir).parts):
            continue
        out.append({"path": p.relative_to(ws_dir).as_posix(), "size": p.stat().st_size})
        if len(out) >= 300:
            break
    return out


def make_http_server(
    *,
    store: TianwenStore,
    coordinator: TianwenCoordinator | None = None,
    host: str = "127.0.0.1",
    port: int = 8798,
) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, code: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_json_body(self) -> dict[str, Any]:
            n = int(self.headers.get("Content-Length") or "0")
            if n <= 0:
                return {}
            raw = self.rfile.read(min(n, 2_000_000))
            return json.loads(raw.decode("utf-8"))

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            if path in ("/", "/index.html"):
                raw = DASHBOARD_HTML.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return

            if path == "/api/campaigns":
                safe_list = [
                    {
                        **{k: v for k, v in c.items() if k != "workspace_dir"},
                        "workspace_name": Path(str(c.get("workspace_dir") or "")).name,
                    }
                    for c in store.list_campaigns()
                ]
                self._send_json(200, {"campaigns": safe_list})
                return

            parts = [p for p in path.split("/") if p]
            if len(parts) == 3 and parts[0] == "api" and parts[1] == "campaign":
                cid = parts[2]
                camp = store.get_campaign(cid)
                if camp is None:
                    self._send_json(404, {"error": "campaign_not_found"})
                    return
                ws = Path(camp["workspace_dir"])
                cs_file = ws / "memory" / "CAMPAIGN_SUMMARY.md"
                plan_file = ws / "shared" / "plan.json"
                plan_obj: dict[str, Any] | None = None
                if plan_file.is_file():
                    try:
                        loaded_plan = json.loads(plan_file.read_text(encoding="utf-8", errors="replace"))
                        if isinstance(loaded_plan, dict):
                            plan_obj = loaded_plan
                    except Exception:
                        plan_obj = None
                latest_seq = store.latest_board_seq(cid)
                board_window = 300
                board_since = max(0, latest_seq - board_window)
                agents_list = store.list_agents(cid)
                cfg = camp.get("config") or {}
                default_model = str(cfg.get("api_model") or "")
                models_pool = cfg.get("models") or {}
                agent_models: dict[str, str] = {}
                for ag in agents_list:
                    aname = str(ag["name"])
                    malias = str(ag.get("model_alias") or "").strip()
                    if malias:
                        mspec = models_pool.get(malias) or {}
                        agent_models[aname] = str(mspec.get("api_model") or malias)
                    else:
                        agent_models[aname] = default_model

                structured_memory: list[dict[str, Any]] = []
                if has_structured_memory(ws):
                    for rel in STANDARD_INJECT_ORDER:
                        fp = ws / rel
                        txt = fp.read_text(encoding="utf-8", errors="replace") if fp.is_file() else ""
                        structured_memory.append(
                            {
                                "path": rel,
                                "bytes": len(txt.encode("utf-8")),
                                "cap": MEMORY_BYTE_CAPS.get(rel) or 0,
                                "content": txt,
                            }
                        )

                ch = camp.get("challenge") or {}
                stages = get_curriculum_stages(ch)
                st_idx = int(camp.get("curriculum_stage_idx") or 0)
                st_obj = get_active_stage(ch, st_idx)
                active_stage = (
                    {
                        "id": st_obj["id"],
                        "label": st_obj.get("label", st_obj["id"]),
                        "index": min(st_idx, len(stages) - 1),
                        "total": len(stages),
                    }
                    if st_obj is not None
                    else None
                )

                safe_camp = {
                    k: v
                    for k, v in camp.items()
                    if k not in ("challenge_json", "config_json", "challenge", "config", "workspace_dir")
                }
                safe_camp["workspace_name"] = ws.name
                self._send_json(
                    200,
                    {
                        "campaign": safe_camp,
                        "agents": agents_list,
                        "default_model": default_model,
                        "agent_models": agent_models,
                        "active_stage": active_stage,
                        "plan": plan_obj,
                        "board": store.get_board_messages(cid, since_seq=board_since, limit=board_window),
                        "board_total": latest_seq,
                        "oracle_receipts": store.list_oracle_receipts(cid),
                        "llm_calls": store.list_llm_calls(cid, limit=100),
                        "tool_stats": store.get_tool_call_stats(cid),
                        "files": _list_workspace_files(ws),
                        "structured_memory": structured_memory,
                        "campaign_summary": cs_file.read_text(encoding="utf-8", errors="replace") if cs_file.is_file() else "",
                    },
                )
                return

            if len(parts) == 4 and parts[0] == "api" and parts[1] == "campaign" and parts[3] == "file":
                cid = parts[2]
                camp = store.get_campaign(cid)
                if camp is None:
                    self._send_json(404, {"error": "campaign_not_found"})
                    return
                qs = parse_qs(parsed.query)
                rel = (qs.get("path") or [""])[0]
                ws = Path(camp["workspace_dir"]).resolve()
                target = (ws / rel).resolve()
                try:
                    target.relative_to(ws)
                except ValueError:
                    self._send_json(403, {"error": "path_outside_workspace"})
                    return
                if not target.is_file():
                    self._send_json(404, {"error": "file_not_found"})
                    return
                content = target.read_text(encoding="utf-8", errors="replace")[:120000]
                self._send_json(200, {"path": rel, "content": content})
                return

            self._send_json(404, {"error": "not_found"})

        def do_POST(self) -> None:
            origin = (self.headers.get("Origin") or "").strip()
            if origin:
                orig_host = urlparse(origin).hostname or ""
                if orig_host not in ("127.0.0.1", "localhost", "::1"):
                    self._send_json(403, {"error": "cross_origin_forbidden"})
                    return
            parsed = urlparse(self.path)
            parts = [p for p in parsed.path.split("/") if p]
            if len(parts) == 4 and parts[0] == "api" and parts[1] == "campaign":
                cid, action = parts[2], parts[3]
                camp = store.get_campaign(cid)
                if camp is None:
                    self._send_json(404, {"error": "campaign_not_found"})
                    return
                if action == "toggle_pause":
                    new_paused = 0 if camp["paused"] else 1
                    store.update_campaign(cid, paused=new_paused, status="paused" if new_paused else "running")
                    self._send_json(200, {"ok": True, "paused": bool(new_paused)})
                    return
                if action == "add_budget":
                    body = self._read_json_body()
                    res = store.add_budget(
                        cid,
                        add_model_calls=int(body.get("add_model_calls", 200)),
                        add_tool_calls=int(body.get("add_tool_calls", 800)),
                    )
                    self._send_json(200, {"ok": True, **res})
                    return
                if action == "post":
                    body = self._read_json_body()
                    text = str(body.get("text") or "").strip()
                    if not text:
                        self._send_json(400, {"error": "empty_text"})
                        return
                    if coordinator is not None:
                        post = coordinator.post_user_message(cid, text)
                    else:
                        post = store.post_board_message(cid, author="operator", body=text, mentions=[], kind="update")
                    self._send_json(200, {"ok": True, "post": post})
                    return
            self._send_json(404, {"error": "not_found"})

    return ThreadingHTTPServer((host, port), Handler)
