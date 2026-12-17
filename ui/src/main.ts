import './styles.css';
import {
  App,
  applyDocumentTheme,
  applyHostStyleVariables,
} from '@modelcontextprotocol/ext-apps';
import { z } from 'zod';
import type {
  JobDetailPayload,
  McpEvent,
  RecentJob,
  RunningJob,
  SnapshotPayload,
  StreamEvent,
} from './types';

type MainTab = 'jobs' | 'events' | 'config';
type InspectorTab = 'stream' | 'files' | 'raw';

interface State {
  connected: boolean;
  canCallTools: boolean;
  snapshot: SnapshotPayload | null;
  selectedJobId: string | null;
  detail: JobDetailPayload | null;
  detailLoading: boolean;
  mainTab: MainTab;
  inspectorTab: InspectorTab;
  liveEnabled: boolean;
  lastError: string;
  cancelConfirmId: string | null;
  cancellingId: string | null;
  inFlightSnapshot: boolean;
  inFlightDetail: boolean;
  lastUpdatedTs: number;
}

const state: State = {
  connected: false,
  canCallTools: false,
  snapshot: null,
  selectedJobId: null,
  detail: null,
  detailLoading: false,
  mainTab: 'jobs',
  inspectorTab: 'stream',
  liveEnabled: true,
  lastError: '',
  cancelConfirmId: null,
  cancellingId: null,
  inFlightSnapshot: false,
  inFlightDetail: false,
  lastUpdatedTs: 0,
};

const app = new App({ name: 'Agent Team Monitor', version: '2.4.0' }, {});
let pollTimer: number | null = null;
let detailPollTimer: number | null = null;
const root = document.getElementById('root') as HTMLElement;

// ---------- Helpers ----------

function esc(v: unknown): string {
  return String(v ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function unwrapToolResult<T>(res: unknown): T | null {
  if (!res || typeof res !== 'object') return null;
  const r = res as Record<string, unknown>;
  const sc = (r.structuredContent ?? r.structured_content) as Record<string, unknown> | undefined;
  if (sc && typeof sc === 'object') {
    const keys = Object.keys(sc);
    if (keys.length === 1 && keys[0] === 'result' && sc.result && typeof sc.result === 'object') {
      return sc.result as T;
    }
    return sc as T;
  }
  const content = r.content;
  if (Array.isArray(content)) {
    for (const block of content) {
      if (block && typeof block === 'object' && typeof (block as Record<string, unknown>).text === 'string') {
        try {
          return JSON.parse((block as Record<string, unknown>).text as string) as T;
        } catch {
          // ignore non-JSON text
        }
      }
    }
  }
  return null;
}

function fmtTime(ts?: number | string): string {
  if (ts == null || ts === '') return '--:--:--';
  if (typeof ts === 'string') {
    const m = ts.match(/(\d{2}:\d{2}:\d{2})/);
    if (m) return m[1];
    return ts;
  }
  const d = new Date(ts * 1000);
  return d.toLocaleTimeString('zh-CN', { hour12: false });
}

function fmtDetail(detail: unknown): string {
  if (detail == null || detail === '') return '';
  if (typeof detail === 'string') return detail;
  try {
    return JSON.stringify(detail);
  } catch {
    return String(detail);
  }
}

function fmtDuration(sec?: number | null): string {
  if (sec == null || Number.isNaN(sec)) return '-';
  if (sec < 60) return `${sec.toFixed(1)}s`;
  const m = Math.floor(sec / 60);
  const s = Math.round(sec % 60);
  return `${m}m ${s}s`;
}

function fmtBytes(n?: number): string {
  if (!n) return '0 B';
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / (1024 * 1024)).toFixed(2)} MB`;
}

function fmtModelBadge(model?: string, effort?: string): string {
  const m = (model || '').trim();
  const e = (effort || '').trim();
  if (m && e) return `${m} · ${e}`;
  return m || e || 'default';
}

function statusPillClass(status?: string): string {
  switch (status) {
    case 'running':
      return 'info';
    case 'success':
      return 'ok';
    case 'permission_denied':
    case 'scope_violation':
    case 'cancelled':
    case 'aborted_by_restart':
    case 'rate_limited':
      return 'warn';
    case 'failed':
    case 'timeout':
    case 'bad_output':
    case 'error':
    case 'head_moved':
    case 'review_modified_files':
    case 'rejected':
    case 'quota_exhausted':
      return 'err';
    default:
      return '';
  }
}

function eventPillClass(kind: string): string {
  if (kind.includes('reject') || kind.includes('fail') || kind.includes('error')) return 'err';
  if (kind.includes('cancel')) return 'warn';
  if (kind.includes('finish')) return 'ok';
  if (kind.includes('start') || kind.includes('pid')) return 'info';
  return '';
}

function workerShortName(tool?: string): string {
  if (tool === 'claude_code') return 'Claude';
  if (tool === 'antigravity_agent') return 'Antigravity';
  if (tool === 'deepseek_worker') return 'DeepSeek';
  return tool || 'Worker';
}

function toFileUri(cwd: string, relOrAbs: string): string {
  const isAbs = /^[a-zA-Z]:[\\/]/.test(relOrAbs) || relOrAbs.startsWith('/');
  const combined = isAbs ? relOrAbs : `${cwd.replace(/[\\/]+$/, '')}/${relOrAbs.replace(/^[\\/]+/, '')}`;
  const normalized = combined.replace(/\\/g, '/');
  return normalized.startsWith('/') ? `file://${encodeURI(normalized)}` : `file:///${encodeURI(normalized)}`;
}

// ---------- Data fetching ----------

function fmtCost(v: unknown, digits = 3): string {
  const n = typeof v === 'number' ? v : Number(v);
  return v != null && Number.isFinite(n) ? `$${n.toFixed(digits)}` : '-';
}

async function refreshSnapshot(): Promise<void> {
  if (!state.canCallTools || state.inFlightSnapshot) return;
  state.inFlightSnapshot = true;
  try {
    const raw = await app.callServerTool({
      name: '_ui_snapshot',
      arguments: { limit_events: 80, limit_recent: 30 },
    });
    const data = unwrapToolResult<SnapshotPayload>(raw);
    if (data && data.server) {
      state.snapshot = data;
      state.lastUpdatedTs = Date.now() / 1000;
      state.lastError = '';
      render();
    }
  } catch (err) {
    state.lastError = err instanceof Error ? err.message : String(err);
    render();
  } finally {
    state.inFlightSnapshot = false;
    scheduleNextPoll();
  }
}

async function refreshJobDetail(jobId: string, silent = false): Promise<void> {
  if (!state.canCallTools) return;
  if (state.inFlightDetail) {
    if (!silent && state.selectedJobId === jobId) {
      state.detailLoading = true;
      render();
    }
    return;
  }
  state.inFlightDetail = true;
  if (!silent) {
    state.detailLoading = true;
    render();
  }
  try {
    const raw = await app.callServerTool({
      name: '_ui_job_detail',
      arguments: { job_id: jobId, max_events: 300 },
    });
    const data = unwrapToolResult<JobDetailPayload>(raw);
    if (data && state.selectedJobId === jobId) {
      state.detail = data;
      state.detailLoading = false;
      render();
    }
  } catch (err) {
    if (state.selectedJobId === jobId) {
      state.detailLoading = false;
      state.lastError = err instanceof Error ? err.message : String(err);
      render();
    }
  } finally {
    state.inFlightDetail = false;
    if (state.selectedJobId && state.selectedJobId !== jobId) {
      const nextId = state.selectedJobId;
      void refreshJobDetail(nextId, false).then(() => scheduleDetailPoll());
    }
  }
}

async function cancelJob(jobId: string): Promise<void> {
  if (!state.canCallTools || state.cancellingId) return;
  state.cancellingId = jobId;
  state.cancelConfirmId = null;
  render();
  try {
    const raw = await app.callServerTool({
      name: '_ui_cancel_job',
      arguments: { job_id: jobId },
    });
    const res = unwrapToolResult<{ ok?: boolean; status?: string; reason?: string; detail?: unknown }>(raw);
    if (res && (res.status === 'rejected' || res.ok === false) && res.status !== 'cancelled') {
      const reason = res.reason || res.status || 'unknown';
      state.lastError = `取消任务被拒绝: ${reason}${res.detail ? ` (${fmtDetail(res.detail)})` : ''}`;
    }
    await refreshSnapshot();
    if (state.selectedJobId === jobId) {
      await refreshJobDetail(jobId, true);
    }
  } catch (err) {
    state.lastError = `取消失败: ${err instanceof Error ? err.message : String(err)}`;
  } finally {
    state.cancellingId = null;
    render();
  }
}

async function openWorkspaceFile(cwd: string, filePath: string): Promise<void> {
  const uri = toFileUri(cwd, filePath);
  try {
    await app.request(
      {
        method: 'com.google.antigravity/toggle-aux-pane',
        params: { tabType: 'fileView', uri },
      } as unknown as Parameters<App['request']>[0],
      z.object({ isError: z.boolean().optional() }).passthrough(),
    );
  } catch {
    // Host doesn't support toggle-aux-pane (e.g. global view or non-Antigravity host)
  }
}

function scheduleNextPoll(): void {
  if (pollTimer !== null) {
    window.clearTimeout(pollTimer);
    pollTimer = null;
  }
  if (!state.liveEnabled || !state.canCallTools) return;
  const hasRunning = (state.snapshot?.running?.length ?? 0) > 0;
  const delay = hasRunning ? 1500 : 3000;
  pollTimer = window.setTimeout(() => {
    void refreshSnapshot();
  }, delay);
}

function scheduleDetailPoll(): void {
  if (detailPollTimer !== null) {
    window.clearTimeout(detailPollTimer);
    detailPollTimer = null;
  }
  if (!state.liveEnabled || !state.canCallTools || !state.selectedJobId) return;
  const jobId = state.selectedJobId;
  const isRunning =
    state.snapshot?.running?.some((j) => j.job_id === jobId) ||
    state.detail?.job?.status === 'running';
  if (!isRunning) return;
  detailPollTimer = window.setTimeout(async () => {
    if (state.selectedJobId === jobId) {
      await refreshJobDetail(jobId, true);
      scheduleDetailPoll();
    }
  }, 1300);
}

function selectJob(jobId: string): void {
  state.selectedJobId = jobId;
  state.cancelConfirmId = null;
  state.detail = null;
  void refreshJobDetail(jobId).then(() => scheduleDetailPoll());
  render();
}

function closeInspector(): void {
  state.selectedJobId = null;
  state.detail = null;
  state.cancelConfirmId = null;
  if (detailPollTimer !== null) {
    window.clearTimeout(detailPollTimer);
    detailPollTimer = null;
  }
  render();
}

// ---------- Rendering ----------

function renderRunningCard(job: RunningJob): string {
  const selected = state.selectedJobId === job.job_id ? 'selected' : '';
  const ls = job.live_summary;
  const preview = ls?.last_title
    ? `[${ls.last_kind}] ${ls.last_title}`
    : job.alive
      ? '运行中，等待首条输出…'
      : '等待进程响应…';
  const rl = ls?.rate_limit;
  const fivePct = rl ? (rl.five_hour ?? rl.five_hour_pct) : null;
  const rlBadge =
    fivePct != null
      ? `<span class="pill warn" title="Claude 5h/7d 配额占用">5h ${Math.round(fivePct)}%</span>`
      : '';
  const isConfirming = state.cancelConfirmId === job.job_id;
  const isCancelling = state.cancellingId === job.job_id;

  return `
    <div class="job-card ${selected}" data-select-job="${esc(job.job_id)}">
      <div class="job-card-head">
        <div class="job-label" title="${esc(job.task_label || job.job_id)}">${esc(job.task_label || job.job_id)}</div>
        <span class="pill ${job.alive ? 'ok' : 'warn'}">${job.alive ? '● ALIVE' : '○ INIT'}</span>
      </div>
      <div class="job-meta-row">
        <span class="pill info">${esc(workerShortName(job.tool))} · ${esc(job.mode)}</span>
        <span class="pill purple">${esc(fmtModelBadge(job.model, job.effort))}</span>
        <span class="pill mono">PID ${esc(job.pid ?? '-')}</span>
        <span class="pill mono">${esc(fmtDuration(job.elapsed_s))}</span>
        ${rlBadge}
        ${job.other_instance ? '<span class="pill">外部实例</span>' : ''}
      </div>
      <div class="live-preview">
        <span class="live-preview-text" title="${esc(preview)}">${esc(preview)}</span>
        <span class="mono" style="color:var(--tx-3);flex-shrink:0;">${esc(ls?.event_count ?? 0)} ev · ${esc(fmtBytes(ls?.stdout_bytes))}</span>
      </div>
      ${
        !job.other_instance
          ? `<div style="display:flex;justify-content:space-between;align-items:center;margin-top:8px;">
               <span class="mono" style="color:var(--tx-3);overflow:hidden;text-overflow:ellipsis;white-space:nowrap;max-width:65%;" title="${esc(job.cwd)}">${esc(job.cwd)}</span>
               ${
                 isConfirming
                   ? `<div style="display:flex;gap:4px;">
                        <button class="btn sm danger" data-cancel-exec="${esc(job.job_id)}">确认取消</button>
                        <button class="btn sm" data-cancel-abort="1">算了</button>
                      </div>`
                   : `<button class="btn sm danger" data-cancel-ask="${esc(job.job_id)}" ${isCancelling ? 'disabled' : ''}>${isCancelling ? '取消中…' : '终止'}</button>`
               }
             </div>`
          : ''
      }
    </div>
  `;
}

function renderJobsTab(snap: SnapshotPayload): string {
  const runningHtml =
    snap.running.length > 0
      ? `<div class="cards-grid">${snap.running.map(renderRunningCard).join('')}</div>`
      : `<div class="empty-box">当前没有运行中的后台员工进程（并发槽位 0 / ${esc(snap.server.max_concurrent_jobs)}）</div>`;

  const recentRows =
    snap.recent.length > 0
      ? `
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>任务 / Job ID</th>
              <th>员工 & 档位</th>
              <th>状态</th>
              <th>耗时</th>
              <th>改动</th>
              <th>费用</th>
            </tr>
          </thead>
          <tbody>
            ${snap.recent
              .map((r: RecentJob) => {
                const sel = state.selectedJobId === r.job_id ? 'selected' : '';
                const cost = fmtCost(r.cost_usd, 3);
                const changes =
                  (r.out_of_scope_count ?? 0) > 0
                    ? `<span class="pill err">越界 ${r.out_of_scope_count}</span>`
                    : (r.denials_count ?? 0) > 0
                      ? `<span class="pill warn">拒权 ${r.denials_count}</span>`
                      : `${r.changed_count ?? 0} 文件`;
                return `
                  <tr class="${sel}" data-select-job="${esc(r.job_id)}">
                    <td>
                      <div class="truncate" style="font-weight:550;" title="${esc(r.task_label || r.job_id)}">${esc(r.task_label || r.job_id)}</div>
                      <div class="mono" style="color:var(--tx-3);">${esc(r.job_id)}</div>
                    </td>
                    <td>
                      <span class="pill">${esc(workerShortName(r.tool))} · ${esc(r.mode)}</span>
                      <div class="mono" style="color:var(--tx-3);margin-top:2px;">${esc(fmtModelBadge(r.model, r.effort))}</div>
                    </td>
                    <td><span class="pill ${statusPillClass(r.status)}">${esc(r.status)}</span></td>
                    <td class="mono">${esc(fmtDuration(r.duration_s))}</td>
                    <td>${changes}</td>
                    <td class="mono">${esc(cost)}</td>
                  </tr>
                `;
              })
              .join('')}
          </tbody>
        </table>
      </div>`
      : `<div class="empty-box">暂无历史任务记录</div>`;

  return `
    <div class="section-hdr">
      <span class="section-title">运行中 (${snap.running.length})</span>
    </div>
    ${runningHtml}
    <div class="section-hdr">
      <span class="section-title">最近任务 (${snap.recent.length})</span>
    </div>
    ${recentRows}
  `;
}

function renderEventsTab(snap: SnapshotPayload): string {
  if (!snap.events || snap.events.length === 0) {
    return `<div class="empty-box">暂无 MCP 后端交互事件记录。发起一次派活后，所有派单、准入、拒绝、PID 绑定、完成与取消事件将实时出现在这里。</div>`;
  }
  return `
    <div class="section-hdr">
      <span class="section-title">跨实例 MCP 交互事件流 (${snap.events.length})</span>
    </div>
    <div class="event-list">
      ${snap.events
        .map((ev: McpEvent) => {
          const clickAttr = ev.job_id ? `data-select-job="${esc(ev.job_id)}"` : '';
          const clickCls = ev.job_id ? 'clickable' : '';
          return `
            <div class="event-row ${clickCls}" ${clickAttr}>
              <div class="event-time">${esc(fmtTime(ev.ts))}</div>
              <div class="event-body">
                <div class="event-head">
                  <span class="pill ${eventPillClass(ev.kind)}">${esc(ev.kind)}</span>
                  ${ev.tool ? `<span class="pill info">${esc(workerShortName(ev.tool))}${ev.mode ? ` · ${esc(ev.mode)}` : ''}</span>` : ''}
                  ${ev.model || ev.effort ? `<span class="pill purple">${esc(fmtModelBadge(ev.model, ev.effort))}</span>` : ''}
                  ${ev.status ? `<span class="pill ${statusPillClass(ev.status)}">${esc(ev.status)}</span>` : ''}
                  ${ev.reason ? `<span class="pill err">${esc(ev.reason)}</span>` : ''}
                  ${ev.job_id ? `<span class="mono" style="color:var(--tx-3);">${esc(ev.job_id)}</span>` : ''}
                </div>
                <div class="event-detail">
                  ${ev.task_label ? `<strong>${esc(ev.task_label)}</strong> — ` : ''}${esc(fmtDetail(ev.detail) || ev.cwd || '')}
                </div>
              </div>
            </div>
          `;
        })
        .join('')}
    </div>
  `;
}

function renderConfigTab(snap: SnapshotPayload): string {
  const srv = snap.server;
  const md = srv.model_defaults;
  const rows = [
    ['Claude 审核 (review)', md?.normal?.claude_review, md?.effective?.claude_review],
    ['Claude 执行 (code)', md?.normal?.claude_code, md?.effective?.claude_code],
    ['Antigravity 审核 (review)', md?.normal?.agy_review, md?.effective?.agy_review],
    ['Antigravity 执行 (code)', md?.normal?.agy_code, md?.effective?.agy_code],
  ] as const;

  const workers = srv.workers || {};
  const skills = srv.skills || {};

  return `
    <div class="section-hdr">
      <span class="section-title">模型与思考档位配置（常态 vs 当前生效）</span>
      <span class="pill ${srv.tier_boost > 0 ? 'purple' : ''}">
        ${srv.tier_boost > 0 ? `临时升档 +${srv.tier_boost}` : '常态档位 (Boost 0)'}
      </span>
    </div>
    <div class="table-wrap" style="margin-bottom:16px;">
      <table>
        <thead>
          <tr>
            <th>场景</th>
            <th>常态默认</th>
            <th>当前生效</th>
          </tr>
        </thead>
        <tbody>
          ${rows
            .map(
              ([label, norm, eff]) => `
            <tr>
              <td style="font-weight:550;">${esc(label)}</td>
              <td class="mono">${esc(fmtModelBadge(norm?.model, norm?.effort))}</td>
              <td><span class="pill ${srv.tier_boost > 0 ? 'purple' : 'ok'} mono">${esc(fmtModelBadge(eff?.model, eff?.effort))}</span></td>
            </tr>
          `,
            )
            .join('')}
        </tbody>
      </table>
    </div>

    <div class="config-grid">
      <div class="config-card">
        <h4>后端服务实例</h4>
        <div class="kv-row"><span>版本</span><span class="mono">${esc(srv.version)} (${esc(srv.build_stamp)})</span></div>
        <div class="kv-row"><span>角色 (Role)</span><span class="mono">${esc(srv.role)}</span></div>
        <div class="kv-row"><span>Server PID</span><span class="mono">${esc(srv.server_pid)}</span></div>
        <div class="kv-row"><span>并发上限</span><span class="mono">${esc(srv.max_concurrent_jobs)}</span></div>
        <div class="kv-row"><span>状态目录</span><span class="mono" style="word-break:break-all;">${esc(srv.state_dir || '-')}</span></div>
      </div>

      <div class="config-card">
        <h4>员工 CLI 健康状态</h4>
        ${(['claude', 'agy', 'deepseek'] as const)
          .map((k) => {
            const w = workers[k];
            return `
              <div class="kv-row">
                <span>${esc(k)}</span>
                <span class="pill ${w?.exists ? 'ok' : 'err'}">${w?.exists ? '✓ 可用' : '✗ 缺失'}</span>
              </div>
            `;
          })
          .join('')}
      </div>

      <div class="config-card">
        <h4>Skill 同步状态</h4>
        ${Object.entries(skills)
          .map(([role, sk]) => {
            if (role === 'error') {
              return `<div class="kv-row"><span>检查失败</span><span class="pill err">${esc(sk)}</span></div>`;
            }
            return `
            <div class="kv-row">
              <span>${esc(role)}</span>
              <span class="pill ${sk?.in_sync ? 'ok' : 'warn'}">${sk?.in_sync ? '✓ 已同步' : '⚠ 需同步'}</span>
            </div>
          `;
          })
          .join('')}
      </div>
    </div>
  `;
}

function renderStreamEvent(ev: StreamEvent): string {
  const kindLabel: Record<string, string> = {
    init: 'INIT',
    thinking: 'THINKING',
    tool_use: 'TOOL',
    tool_result: 'RESULT',
    text: 'ASSISTANT',
    rate_limit: 'QUOTA',
    step: 'STEP',
    result: 'DONE',
    error: 'ERROR',
  };
  const label = kindLabel[ev.kind] || ev.kind.toUpperCase();

  if (ev.kind === 'rate_limit' && ev.meta) {
    const rawFive = ev.meta.five_hour ?? ev.meta.five_hour_pct;
    const rawSeven = ev.meta.seven_day ?? ev.meta.seven_day_pct;
    const five = typeof rawFive === 'number' ? rawFive : null;
    const seven = typeof rawSeven === 'number' ? rawSeven : null;
    return `
      <div class="stream-item rate_limit">
        <div class="stream-head">
          <span>${esc(label)} · ${esc(ev.title)}</span>
          <span class="mono" style="color:var(--tx-3);">#${ev.index}</span>
        </div>
        ${
          five != null
            ? `<div style="margin-top:5px;font-size:11px;">5h 窗口: <strong>${Math.round(five)}%</strong>
                 <div class="meter-bar"><div class="meter-fill" style="width:${Math.min(100, Math.round(five))}%;"></div></div>
               </div>`
            : ''
        }
        ${
          seven != null
            ? `<div style="margin-top:5px;font-size:11px;">7d 窗口: <strong>${Math.round(seven)}%</strong>
                 <div class="meter-bar"><div class="meter-fill" style="width:${Math.min(100, Math.round(seven))}%;"></div></div>
               </div>`
            : ''
        }
      </div>
    `;
  }

  const collapsible = ev.kind === 'thinking' || ev.kind === 'tool_result' || (ev.body && ev.body.length > 260);
  const bodyHtml = ev.body
    ? collapsible
      ? `<details><summary>展开详情 (${ev.body.length} 字符)</summary><pre class="stream-pre">${esc(ev.body)}</pre></details>`
      : `<pre class="stream-pre">${esc(ev.body)}</pre>`
    : '';

  return `
    <div class="stream-item ${esc(ev.kind)}">
      <div class="stream-head">
        <span><span class="pill" style="margin-right:5px;">${esc(label)}</span>${esc(ev.title)}</span>
        <span class="mono" style="color:var(--tx-3);">#${ev.index}</span>
      </div>
      ${bodyHtml}
    </div>
  `;
}

function renderInspector(): string {
  if (!state.selectedJobId) return '';
  const d = state.detail;
  const job = d?.job;

  if (state.detailLoading && !job) {
    return `
      <aside class="inspector">
        <div class="inspector-head">
          <div class="inspector-top">
            <strong class="mono">${esc(state.selectedJobId)}</strong>
            <button class="btn sm" data-close-inspector="1">关闭</button>
          </div>
        </div>
        <div class="inspector-body"><div class="empty-box">正在加载任务实时详情…</div></div>
      </aside>
    `;
  }

  if (!d || !d.ok || !job) {
    return `
      <aside class="inspector">
        <div class="inspector-head">
          <div class="inspector-top">
            <strong class="mono">${esc(state.selectedJobId)}</strong>
            <button class="btn sm" data-close-inspector="1">关闭</button>
          </div>
        </div>
        <div class="inspector-body"><div class="empty-box">无法加载详情：${esc(d?.reason || 'unknown')}</div></div>
      </aside>
    `;
  }

  const isRunning = job.status === 'running';
  const fileBase = job.repo_root || job.cwd || '';
  let bodyContent = '';

  if (state.inspectorTab === 'stream') {
    const events = d.stream_events || [];
    bodyContent = `
      ${
        job.summary
          ? `<div class="stream-item result" style="margin-bottom:10px;">
               <div class="stream-head"><span>最终摘要 (${esc(job.status)})</span></div>
               <pre class="stream-pre">${esc(job.summary)}</pre>
             </div>`
          : ''
      }
      <div class="section-hdr">
        <span class="section-title">实时交互流 (${events.length} / ${d.total_stream_events ?? events.length})</span>
        <span class="mono" style="color:var(--tx-3);">${esc(fmtBytes(d.stdout_bytes))}</span>
      </div>
      ${
        events.length > 0
          ? `<div class="stream-list">${events.map(renderStreamEvent).join('')}</div>`
          : `<div class="empty-box">${isRunning ? '正在等待员工输出首条结构化事件…' : '该任务没有结构化流事件（可在「Prompt & 日志」查看原始输出）'}</div>`
      }
    `;
  } else if (state.inspectorTab === 'files') {
    const renderFiles = (title: string, files: string[] | undefined, cls = '', clickable = true) => {
      if (!files || files.length === 0) return '';
      return `
        <div class="section-hdr"><span class="section-title">${esc(title)} (${files.length})</span></div>
        <div class="file-chip-list">
          ${files
            .map(
              (f) => `
            <div class="file-row ${cls} ${clickable ? 'clickable' : ''}" ${
              clickable ? `data-open-file="${esc(f)}" data-open-cwd="${esc(fileBase)}"` : ''
            }>
              <span>${esc(f)}</span>
              ${clickable ? '<span style="color:var(--tx-3);font-size:10px;">在侧栏打开 ↗</span>' : ''}
            </div>`,
            )
            .join('')}
        </div>
      `;
    };

    const denials = job.permission_denials || [];
    bodyContent = `
      ${renderFiles('已修改文件 (changed_files)', job.changed_files)}
      ${renderFiles('越界改动 (out_of_scope_files)', job.out_of_scope_files, 'danger')}
      ${renderFiles('只读审查改动 (modified_files)', job.modified_files, 'danger')}
      ${renderFiles('并行任务改动 (concurrent_job_changes)', job.concurrent_job_changes)}
      ${renderFiles('白名单路径 (allowed_paths)', job.allowed_paths, '', false)}
      ${
        denials.length > 0
          ? `<div class="section-hdr"><span class="section-title">被拒绝的权限 (${denials.length})</span></div>
             <div class="stream-list">
               ${denials
                 .map(
                   (pd) => `
                 <div class="stream-item error">
                   <div class="stream-head"><span>${esc(pd.tool_name)}</span></div>
                   <pre class="stream-pre">${esc(pd.input_preview)}</pre>
                 </div>`,
                 )
                 .join('')}
             </div>`
          : ''
      }
      ${
        !job.changed_files?.length &&
        !job.out_of_scope_files?.length &&
        !job.modified_files?.length &&
        !job.allowed_paths?.length &&
        !denials.length
          ? `<div class="empty-box">暂无文件变更或权限记录</div>`
          : ''
      }
    `;
  } else {
    bodyContent = `
      <div class="section-hdr"><span class="section-title">日志目录</span></div>
      <div class="file-row" style="margin-bottom:10px;">${esc(job.log_dir || '-')}</div>

      <div class="section-hdr"><span class="section-title">发送给员工的 Prompt</span></div>
      <pre class="stream-pre" style="max-height:240px;margin-bottom:12px;">${esc(d.prompt || '(未记录)')}</pre>

      ${
        d.stderr_tail
          ? `<div class="section-hdr"><span class="section-title">Stderr</span></div>
             <pre class="stream-pre" style="max-height:180px;margin-bottom:12px;color:var(--err);">${esc(d.stderr_tail)}</pre>`
          : ''
      }

      <div class="section-hdr"><span class="section-title">Raw Stdout 尾部</span></div>
      <pre class="stream-pre" style="max-height:260px;">${esc(d.raw_tail || '(空)')}</pre>
    `;
  }

  return `
    <aside class="inspector">
      <div class="inspector-head">
        <div class="inspector-top">
          <div style="min-width:0;">
            <div style="font-weight:650;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${esc(job.task_label || job.job_id)}</div>
            <div class="mono" style="color:var(--tx-3);">${esc(job.job_id)}</div>
          </div>
          <div style="display:flex;gap:5px;flex-shrink:0;">
            ${
              isRunning && !job.other_instance
                ? `<button class="btn sm danger" data-cancel-exec="${esc(job.job_id)}" ${state.cancellingId === job.job_id ? 'disabled' : ''}>终止进程</button>`
                : ''
            }
            <button class="btn sm" data-refresh-detail="1">刷新</button>
            <button class="btn sm" data-close-inspector="1">✕</button>
          </div>
        </div>
        <div class="job-meta-row" style="margin-bottom:0;">
          <span class="pill ${statusPillClass(job.status)}">${esc(job.status)}</span>
          <span class="pill info">${esc(workerShortName(job.tool))} · ${esc(job.mode)}</span>
          <span class="pill purple">${esc(fmtModelBadge(job.model, job.effort))}</span>
          <span class="pill mono">${esc(fmtDuration(job.duration_s ?? job.elapsed_s))}</span>
          ${job.num_turns != null ? `<span class="pill mono">${esc(job.num_turns)} turns</span>` : ''}
          ${job.cost_usd != null ? `<span class="pill mono">${esc(fmtCost(job.cost_usd, 4))}</span>` : ''}
          ${job.quota_signal ? `<span class="pill err mono">${esc(job.quota_signal)}</span>` : ''}
          ${job.rate_limit_signal ? `<span class="pill warn mono">${esc(job.rate_limit_signal)}</span>` : ''}
        </div>
      </div>

      <div class="inspector-tabs">
        <button class="tab ${state.inspectorTab === 'stream' ? 'active' : ''}" data-itab="stream">实时流</button>
        <button class="tab ${state.inspectorTab === 'files' ? 'active' : ''}" data-itab="files">文件 & 权限</button>
        <button class="tab ${state.inspectorTab === 'raw' ? 'active' : ''}" data-itab="raw">Prompt & 日志</button>
      </div>

      <div class="inspector-body" id="inspector-body">${bodyContent}</div>
    </aside>
  `;
}

function render(): void {
  const prevMainScroll = root.querySelector('.main-pane')?.scrollTop ?? 0;
  const prevInspEl = root.querySelector('#inspector-body');
  const prevInspScroll = prevInspEl?.scrollTop ?? 0;
  const wasAtBottom =
    prevInspEl != null &&
    prevInspEl.scrollHeight - prevInspEl.scrollTop - prevInspEl.clientHeight < 40;

  const snap = state.snapshot;
  const srv = snap?.server;
  const runCount = snap?.running?.length ?? 0;
  const maxJobs = srv?.max_concurrent_jobs ?? 4;

  const dotClass = state.lastError
    ? 'error'
    : !state.liveEnabled
      ? 'paused'
      : runCount > 0
        ? 'active'
        : '';

  const boostBadge =
    srv && srv.tier_boost > 0
      ? `<span class="pill purple" title="已启用临时升档">⚡ 升档 +${srv.tier_boost}</span>`
      : '';

  const cq = snap?.usage?.claude_quota;
  const cq5 = cq?.five_hour;
  const cq5Util = typeof cq5?.utilization === 'number' && Number.isFinite(cq5.utilization) ? cq5.utilization : null;
  const cq5Pct = cq5Util != null ? Math.round(cq5Util <= 2 ? cq5Util * 100 : cq5Util) : null;
  const cq5ResetPassed =
    typeof cq5?.resets_at_epoch === 'number' && Number.isFinite(cq5.resets_at_epoch)
      ? Date.now() / 1000 >= cq5.resets_at_epoch
      : false;
  const cqCls = cq5ResetPassed
    ? ''
    : cq5?.status === 'rejected' || (cq5Pct != null && cq5Pct >= 95)
      ? 'err'
      : cq5Pct != null && cq5Pct >= 85
        ? 'warn'
        : '';
  const cqTitle = [
    cq5?.resets_at ? `5h 重置: ${cq5.resets_at}${cq5ResetPassed ? '（已重置）' : ''}` : '',
    cq?.seven_day?.utilization != null ? `7d: ${Math.round(cq.seven_day.utilization <= 2 ? cq.seven_day.utilization * 100 : cq.seven_day.utilization)}%` : '',
    cq?.sampled_at ? `采样: ${cq.sampled_at}` : '',
  ]
    .filter(Boolean)
    .join(' · ');
  const quotaBadge =
    cq5Pct != null
      ? `<span class="pill ${cqCls} mono" title="${esc(cqTitle)}">${cq5ResetPassed ? 'Claude 5h 已重置' : `Claude 5h ${cq5Pct}%`}</span>`
      : '';

  let mainContent = `<div class="empty-box">正在连接 Agent Team MCP 后端…</div>`;
  if (snap) {
    if (state.mainTab === 'jobs') mainContent = renderJobsTab(snap);
    else if (state.mainTab === 'events') mainContent = renderEventsTab(snap);
    else mainContent = renderConfigTab(snap);
  }

  root.innerHTML = `
    <header class="topbar">
      <div class="brand">
        <span class="pulse-dot ${dotClass}"></span>
        <span class="brand-title">Agent Team Monitor</span>
        ${srv ? `<span class="pill mono">${esc(srv.role)} · v${esc(srv.version)}</span>` : ''}
        ${boostBadge}
      </div>
      <div class="topbar-controls">
        ${quotaBadge}
        <span class="pill ${runCount > 0 ? 'ok' : ''}">并发 ${runCount} / ${maxJobs}</span>
        <button class="btn sm" data-toggle-live="1">${state.liveEnabled ? '⏸ 暂停轮询' : '▶ 恢复实时'}</button>
        <button class="btn sm" data-manual-refresh="1">↻ 刷新</button>
      </div>
    </header>

    <div class="nav-row">
      <div class="tabs">
        <button class="tab ${state.mainTab === 'jobs' ? 'active' : ''}" data-mtab="jobs">总览 & 任务 (${runCount}/${snap?.recent?.length ?? 0})</button>
        <button class="tab ${state.mainTab === 'events' ? 'active' : ''}" data-mtab="events">MCP 交互流 (${snap?.events?.length ?? 0})</button>
        <button class="tab ${state.mainTab === 'config' ? 'active' : ''}" data-mtab="config">档位 & 健康</button>
      </div>
      <div class="meta-ts">${state.lastUpdatedTs ? `更新于 ${fmtTime(state.lastUpdatedTs)}` : '等待数据'}</div>
    </div>

    ${
      state.lastError
        ? `<div class="banner-err"><span>${esc(state.lastError)}</span><button class="btn sm" data-clear-err="1">忽略</button></div>`
        : ''
    }

    <div class="workspace">
      <main class="main-pane">${mainContent}</main>
      ${renderInspector()}
    </div>
  `;

  const newMain = root.querySelector('.main-pane');
  if (newMain) newMain.scrollTop = prevMainScroll;
  const newInsp = root.querySelector('#inspector-body');
  if (newInsp) {
    if (wasAtBottom && state.inspectorTab === 'stream' && state.detail?.job?.status === 'running') {
      newInsp.scrollTop = newInsp.scrollHeight;
    } else {
      newInsp.scrollTop = prevInspScroll;
    }
  }
}

// ---------- Event delegation ----------

root.addEventListener('click', (e) => {
  const target = e.target as HTMLElement;

  const cancelAsk = target.closest<HTMLElement>('[data-cancel-ask]');
  if (cancelAsk) {
    e.stopPropagation();
    state.cancelConfirmId = cancelAsk.dataset.cancelAsk || null;
    render();
    return;
  }

  const cancelAbort = target.closest<HTMLElement>('[data-cancel-abort]');
  if (cancelAbort) {
    e.stopPropagation();
    state.cancelConfirmId = null;
    render();
    return;
  }

  const cancelExec = target.closest<HTMLElement>('[data-cancel-exec]');
  if (cancelExec) {
    e.stopPropagation();
    const id = cancelExec.dataset.cancelExec;
    if (id) void cancelJob(id);
    return;
  }

  const mtab = target.closest<HTMLElement>('[data-mtab]');
  if (mtab) {
    state.mainTab = mtab.dataset.mtab as MainTab;
    render();
    return;
  }

  const itab = target.closest<HTMLElement>('[data-itab]');
  if (itab) {
    state.inspectorTab = itab.dataset.itab as InspectorTab;
    render();
    return;
  }

  if (target.closest('[data-toggle-live]')) {
    state.liveEnabled = !state.liveEnabled;
    render();
    scheduleNextPoll();
    scheduleDetailPoll();
    return;
  }

  if (target.closest('[data-manual-refresh]')) {
    void refreshSnapshot();
    if (state.selectedJobId) void refreshJobDetail(state.selectedJobId, true);
    return;
  }

  if (target.closest('[data-refresh-detail]')) {
    if (state.selectedJobId) void refreshJobDetail(state.selectedJobId, false);
    return;
  }

  if (target.closest('[data-close-inspector]')) {
    closeInspector();
    return;
  }

  if (target.closest('[data-clear-err]')) {
    state.lastError = '';
    render();
    return;
  }

  const openFile = target.closest<HTMLElement>('[data-open-file]');
  if (openFile) {
    const file = openFile.dataset.openFile;
    const cwd = openFile.dataset.openCwd || '';
    if (file) void openWorkspaceFile(cwd, file);
    return;
  }

  const selectEl = target.closest<HTMLElement>('[data-select-job]');
  if (selectEl) {
    const id = selectEl.dataset.selectJob;
    if (id) selectJob(id);
  }
});

// ---------- MCP App Bootstrap ----------

function applyContext(ctx: ReturnType<App['getHostContext']>): void {
  if (!ctx) return;
  if (ctx.theme) applyDocumentTheme(ctx.theme);
  if (ctx.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
}

app.ontoolinput = ({ arguments: args }) => {
  const focus = args && typeof args === 'object' ? (args as Record<string, unknown>).job_id : '';
  if (typeof focus === 'string' && focus.trim()) {
    state.selectedJobId = focus.trim();
  }
  render();
};

app.ontoolresult = (result) => {
  const data = unwrapToolResult<SnapshotPayload>(result);
  if (data && data.server) {
    state.snapshot = data;
    state.lastUpdatedTs = Date.now() / 1000;
    if (data.focus_job_id) {
      selectJob(data.focus_job_id);
    } else if (!state.selectedJobId && data.running.length === 1) {
      selectJob(data.running[0].job_id);
    } else {
      render();
    }
    scheduleNextPoll();
  }
};

app.onhostcontextchanged = (ctx) => {
  applyContext(ctx);
};

async function boot(): Promise<void> {
  render();
  try {
    await app.connect();
    state.connected = true;
    applyContext(app.getHostContext());
    const caps = app.getHostCapabilities();
    state.canCallTools = Boolean(caps?.serverTools);
    if (state.canCallTools) {
      await refreshSnapshot();
    }
    scheduleNextPoll();
  } catch (err) {
    // Offline preview fallback if opened directly in a browser
    const mock = (window as unknown as { __MOCK_SNAPSHOT__?: SnapshotPayload }).__MOCK_SNAPSHOT__;
    if (mock) {
      state.snapshot = mock;
      state.lastUpdatedTs = Date.now() / 1000;
      render();
    } else {
      state.lastError = `未连接到 MCP 宿主: ${err instanceof Error ? err.message : String(err)}`;
      render();
    }
  }
}

void boot();
