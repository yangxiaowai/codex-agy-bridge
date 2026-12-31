import './styles.css';
import {
  App,
  applyDocumentTheme,
  applyHostStyleVariables,
} from '@modelcontextprotocol/ext-apps';

type AppKind = 'codex' | 'antigravity' | (string & {});

interface HarnessSpecInfo {
  kind: string;
  display_name: string;
  short_tag: string;
  glyph?: string;
  accent_color?: string;
  capabilities?: Record<string, boolean>;
}

interface ContinuityBrief {
  has_context: boolean;
  turn_outcome: string;
  needs_continuation: boolean;
  active_user_goal: string;
  initial_user_goal?: string;
  last_harness: string;
  last_harness_label: string;
  last_model?: string;
  last_assistant_summary?: string;
  trailing_tool_steps?: number;
  pending_tasks?: string[];
  completed_tasks?: string[];
  recently_touched_files?: string[];
  git_state?: {
    is_git_repo?: boolean;
    git_branch?: string;
    git_sha?: string;
    dirty_count?: number;
    dirty_files?: string[];
  };
  resume_prompt: string;
}

interface Binding {
  shared_id: string;
  app_kind: AppKind;
  native_id: string;
  device_id?: string;
  device_name?: string;
  is_local_device?: boolean;
  originator: string;
  model: string;
  synced_seq: number;
  unsynced_peer_events?: number;
  sync_state?: 'in_sync' | 'behind';
  native_active?: boolean;
  turn_running?: boolean;
  writer_locked?: boolean;
}

interface QueueItem {
  id: number;
  shared_id: string;
  target_app: AppKind;
  sender_app?: string;
  message_text: string;
  status: string;
  error_text?: string;
  created_at_ms: number;
}

interface LockInfo {
  locked: boolean;
  stale?: boolean;
  stale_reason?: string;
  age_ms?: number;
  via_hub?: boolean;
  lease?: {
    holder_app: AppKind;
    holder_native_id: string;
    holder_client?: string;
    holder_device_id?: string;
    holder_device_name?: string;
    acquired_at_ms: number;
  } | null;
}

interface SharedSession {
  shared_id: string;
  title: string;
  badged_title?: string;
  origin_badge?: string;
  contributing_apps?: AppKind[];
  workspace_path: string;
  repo_fingerprint?: string;
  git_branch?: string;
  latest_seq: number;
  updated_at_ms: number;
  pending_queue_count?: number;
  bindings: Binding[];
  lock: LockInfo;
}

interface ProjectInfo {
  project_key: string;
  workspace_path: string;
  workspace_paths?: string[];
  name: string;
  display_name: string;
  codex_name?: string;
  agy_name?: string;
  names_differ?: boolean;
  codex_count: number;
  codex_unbound: number;
  antigravity_count: number;
  antigravity_unbound: number;
  shared_count: number;
  codex_project_id?: string;
  agy_project_id?: string;
  repo_fingerprint?: string;
  contributing_apps?: AppKind[];
  origin_badge?: string;
  latest_updated_ms: number;
}

interface PeerDevice {
  device_id: string;
  device_name: string;
  role: string;
  platform?: string;
  is_local?: boolean;
  online?: boolean;
}

interface NativeItem {
  app_kind: AppKind;
  native_id: string;
  title: string;
  preview: string;
  workspace_path: string;
  originator: string;
  model: string;
  updated_at_ms: number;
  native_active: boolean;
  shared_id?: string | null;
}

interface BridgeEvent {
  seq: number;
  origin_app: AppKind;
  origin_native_id: string;
  origin_client: string;
  origin_device_name?: string;
  model: string;
  role: string;
  content_md: string;
  changed_files?: string[];
  git_branch?: string;
  git_sha?: string;
  created_at_ms: number;
}

interface AutoSyncStatus {
  enabled: boolean;
  running?: boolean;
  interval_sec?: number;
  max_projects?: number;
  max_per_project?: number;
  agy_live_push_mode?: 'initial_only' | 'always' | 'off';
  last_run_ms?: number;
  last_summary?: {
    projects_checked?: number;
    projects_synced?: number;
    to_codex?: number;
    to_antigravity?: number;
    refreshed?: number;
    mirrored_sessions?: number;
    errors?: number;
  };
}

interface SessionsPayload {
  shared_sessions: SharedSession[];
  codex_threads: NativeItem[];
  antigravity_conversations: NativeItem[];
  extra_sessions?: Record<string, NativeItem[]>;
  harnesses?: HarnessSpecInfo[];
  devices?: PeerDevice[];
  auto_sync?: AutoSyncStatus;
  remote?: {
    mode: string;
    hub_url?: string;
    has_folder_sync?: boolean;
    local_device?: { device_id: string; device_name: string };
  };
  summary: {
    shared_count: number;
    codex_count: number;
    antigravity_count: number;
    locked_count: number;
    device_count?: number;
  };
  focus_shared_id?: string;
}

type Selection =
  | { mode: 'shared'; sharedId: string }
  | { mode: 'standalone'; appKind: AppKind; nativeId: string };

// ------------------------------------------------------------------
// Dual-Mode Transport (MCP App iframe via ext-apps OR Localhost REST/SSE)
// ------------------------------------------------------------------

const isEmbeddedIframe = (() => {
  try {
    return window.self !== window.top;
  } catch {
    return true;
  }
})();

const bridgeToken =
  document.querySelector<HTMLMetaElement>('meta[name="bridge-token"]')?.content || '';

let mcpApp: App | null = null;
let hostCaps: Record<string, unknown> = {};

async function callBackend(tool: string, args: Record<string, unknown> = {}): Promise<any> {
  if (mcpApp) {
    const res = await mcpApp.callServerTool({ name: tool, arguments: args });
    const sc = (res as any)?.structuredContent;
    if (sc && typeof sc === 'object') return sc;
    const text = (res as any)?.content?.[0]?.text || '{}';
    try {
      return JSON.parse(text);
    } catch {
      return { ok: !(res as any)?.isError, message: text };
    }
  }

  // Standalone localhost HTTP Daemon mode
  const headers: Record<string, string> = {
    'Content-Type': 'application/json',
  };
  if (bridgeToken) headers['Authorization'] = `Bearer ${bridgeToken}`;

  if (tool === 'bridge_list_sessions' || tool === 'bridge_open_console') {
    const q = new URLSearchParams();
    if (args.workspace_path) q.set('workspace', String(args.workspace_path));
    if (args.query) q.set('q', String(args.query));
    if (args.limit) q.set('limit', String(args.limit));
    const r = await fetch(`/api/sessions?${q.toString()}`, { headers });
    return r.json();
  }
  if (tool === 'bridge_read_timeline') {
    const q = new URLSearchParams();
    for (const [k, v] of Object.entries(args)) {
      if (v !== undefined && v !== null && v !== '') q.set(k, String(v));
    }
    const r = await fetch(`/api/timeline?${q.toString()}`, { headers });
    return r.json();
  }
  if (tool === 'bridge_bind_sessions') {
    const r = await fetch('/api/bind', { method: 'POST', headers, body: JSON.stringify(args) });
    return r.json();
  }
  if (tool === 'bridge_unbind_session') {
    const r = await fetch('/api/unbind', { method: 'POST', headers, body: JSON.stringify(args) });
    return r.json();
  }
  if (tool === 'bridge_handoff') {
    const r = await fetch('/api/handoff', { method: 'POST', headers, body: JSON.stringify(args) });
    return r.json();
  }
  if (tool === 'bridge_queue_message') {
    const act = String(args.action || 'enqueue');
    if (act === 'drain') {
      const r = await fetch('/api/queue/drain', { method: 'POST', headers, body: JSON.stringify(args) });
      return r.json();
    }
    if (act === 'cancel') {
      const r = await fetch('/api/queue/cancel', { method: 'POST', headers, body: JSON.stringify(args) });
      return r.json();
    }
    const r = await fetch('/api/queue', { method: 'POST', headers, body: JSON.stringify(args) });
    return r.json();
  }
  if (tool === 'bridge_lock_control') {
    const action = String(args.action || 'inspect');
    if (action === 'inspect') {
      const r = await fetch(`/api/lock/inspect?shared_id=${encodeURIComponent(String(args.shared_id))}`, { headers });
      return r.json();
    }
    const endpoint = action === 'release' ? '/api/lock/release' : '/api/lock/acquire';
    const body =
      action === 'release'
        ? { shared_id: args.shared_id, force: true }
        : {
            shared_id: args.shared_id,
            holder_app: args.app_kind || 'antigravity',
            holder_native_id: args.native_id || 'manual',
            force_steal: action === 'steal',
          };
    const r = await fetch(endpoint, { method: 'POST', headers, body: JSON.stringify(body) });
    return r.json();
  }
  if (tool === 'bridge_sync_now') {
    const r = await fetch('/api/sync/now', { method: 'POST', headers, body: '{}' });
    return r.json();
  }
  if (tool === 'bridge_list_projects') {
    const r = await fetch('/api/projects', { headers });
    return r.json();
  }
  if (tool === 'bridge_sync_project') {
    const r = await fetch('/api/sync_project', { method: 'POST', headers, body: JSON.stringify(args) });
    return r.json();
  }
  if (tool === 'bridge_mirror_now') {
    const r = await fetch('/api/mirror', { method: 'POST', headers, body: JSON.stringify(args) });
    return r.json();
  }
  if (tool === 'bridge_auto_sync') {
    const hasWrite = 'enabled' in args || 'run_now' in args || 'interval_sec' in args || 'agy_live_push_mode' in args;
    const r = await fetch('/api/auto_sync', {
      method: hasWrite ? 'POST' : 'GET',
      headers,
      body: hasWrite ? JSON.stringify(args) : undefined,
    });
    return r.json();
  }
  if (tool === 'bridge_devices') {
    const r = await fetch('/api/devices', { headers });
    return r.json();
  }
  if (tool === 'bridge_archive_session') {
    const r = await fetch('/api/session/archive', { method: 'POST', headers, body: JSON.stringify(args) });
    return r.json();
  }
  if (tool === 'bridge_delete_session') {
    const r = await fetch('/api/session/delete', { method: 'POST', headers, body: JSON.stringify(args) });
    return r.json();
  }
  if (tool === 'bridge_cleanup_sessions') {
    const r = await fetch('/api/cleanup', { method: 'POST', headers, body: JSON.stringify(args) });
    return r.json();
  }
  if (tool === 'bridge_health') {
    const r = await fetch('/api/health', { headers });
    return r.json();
  }
  return { ok: false, error: `Unsupported tool ${tool}` };
}

// ------------------------------------------------------------------
// State & DOM References
// ------------------------------------------------------------------

let stateData: SessionsPayload = {
  shared_sessions: [],
  codex_threads: [],
  antigravity_conversations: [],
  summary: { shared_count: 0, codex_count: 0, antigravity_count: 0, locked_count: 0 },
};
let activeTab: 'shared' | 'projects' | 'codex' | 'antigravity' = 'projects';
let searchTerm = '';
let selectedProjectKey = '';
let projectsCache: ProjectInfo[] = [];
let autoSyncState: AutoSyncStatus = { enabled: false, running: false, interval_sec: 20 };
let selection: Selection | null = null;
let targetApp: AppKind = 'codex';
let lastTimelineEvents: BridgeEvent[] = [];
let prependedOlderEvents: BridgeEvent[] = [];
let hasOlderTimelineEvents = false;
let oldestLoadedSeq = 0;
let timelineFilterTerm = '';
let chatOnlyMode = false;
let currentDetailSession: Record<string, any> = {};
let currentContinuity: ContinuityBrief | null = null;
const harnessSpecs: Record<string, HarnessSpecInfo> = {};
let lastTimelineTitle = '';
let lastSelectedKey = '';
let lastTimelineFingerprint = '';
let lastCopyAnnouncement = '';
const copyFeedbackTimers = new WeakMap<HTMLElement, number>();
let pendingLockAction: { sharedId: string; mode: 'release' | 'steal' } | null = null;
let pendingDeleteAction: { label: string; args: Record<string, unknown> } | null = null;
let timeFilterDays: 7 | 30 | 0 = (() => {
  try {
    const v = Number(window.localStorage.getItem('bridge_time_days') ?? '30');
    return v === 7 || v === 30 || v === 0 ? v : 30;
  } catch {
    return 30;
  }
})();
let hideTinyProjects: boolean = (() => {
  try {
    const v = window.localStorage.getItem('bridge_hide_tiny');
    return v === null ? true : v === '1';
  } catch {
    return true;
  }
})();
const realAppIcons: Partial<Record<AppKind, string>> = {};
const projectOpenState: Record<string, boolean> = {};

function isWithinTimeWindow(updatedAtMs: number): boolean {
  if (!timeFilterDays || timeFilterDays <= 0) return true;
  if (!updatedAtMs || updatedAtMs <= 0) return true;
  return Date.now() - updatedAtMs <= timeFilterDays * 86400_000;
}

type ProjectSessionItem =
  | { kind: 'shared'; updated_at_ms: number; session: SharedSession }
  | { kind: 'native'; updated_at_ms: number; item: NativeItem };

function getProjectSessions(p: ProjectInfo, q: string): ProjectSessionItem[] {
  const roots = new Set(
    (p.workspace_paths && p.workspace_paths.length > 0 ? p.workspace_paths : [p.workspace_path]).filter(Boolean),
  );
  const fp = p.repo_fingerprint || '';
  const matchWs = (ws: string, itemFp?: string) =>
    (Boolean(ws) && roots.has(ws)) || (Boolean(fp) && Boolean(itemFp) && itemFp === fp);
  const matchQuery = (title: string, id: string) => {
    if (!q) return true;
    return title.toLowerCase().includes(q) || id.toLowerCase().includes(q);
  };

  const out: ProjectSessionItem[] = [];
  const boundCodexIds = new Set<string>();
  const boundAgyIds = new Set<string>();

  for (const s of stateData.shared_sessions) {
    if (!matchWs(s.workspace_path, s.repo_fingerprint)) continue;
    for (const b of s.bindings) {
      if (b.app_kind === 'codex') boundCodexIds.add(b.native_id);
      else boundAgyIds.add(b.native_id);
    }
    if (!q && !isWithinTimeWindow(s.updated_at_ms || 0)) continue;
    if (!matchQuery(s.title, s.shared_id)) continue;
    out.push({ kind: 'shared', updated_at_ms: s.updated_at_ms || 0, session: s });
  }

  for (const t of stateData.codex_threads) {
    if (boundCodexIds.has(t.native_id) || t.shared_id) continue;
    if (!matchWs(t.workspace_path)) continue;
    if (!q && !isWithinTimeWindow(t.updated_at_ms || 0)) continue;
    if (!matchQuery(t.title, t.native_id)) continue;
    out.push({ kind: 'native', updated_at_ms: t.updated_at_ms || 0, item: t });
  }

  for (const c of stateData.antigravity_conversations) {
    if (boundAgyIds.has(c.native_id) || c.shared_id) continue;
    if (!matchWs(c.workspace_path)) continue;
    if (!q && !isWithinTimeWindow(c.updated_at_ms || 0)) continue;
    if (!matchQuery(c.title, c.native_id)) continue;
    out.push({ kind: 'native', updated_at_ms: c.updated_at_ms || 0, item: c });
  }

  out.sort((a, b) => b.updated_at_ms - a.updated_at_ms);
  return out;
}

function buildProjectSessionButton(entry: ProjectSessionItem): HTMLButtonElement {
  const btn = el('button', 'session-card');
  btn.type = 'button';

  if (entry.kind === 'shared') {
    const s = entry.session;
    if (selection?.mode === 'shared' && selection.sharedId === s.shared_id) {
      btn.classList.add('selected');
    }
    const top = el('div', 'card-top');
    const titleWrap = el('div', 'card-title-wrap');
    const apps: AppKind[] =
      s.contributing_apps && s.contributing_apps.length > 0
        ? s.contributing_apps
        : Array.from(new Set(s.bindings.map((b) => b.app_kind)));
    titleWrap.appendChild(createOriginIcons(apps.length > 0 ? apps : ['codex', 'antigravity'], true));
    titleWrap.appendChild(el('span', 'card-title', cleanDisplayTitle(s.title)));
    top.appendChild(titleWrap);
    const codexRunning = s.bindings.some((b) => b.app_kind === 'codex' && b.turn_running);
    const codexTabOpen = s.bindings.some((b) => b.app_kind === 'codex' && b.writer_locked && !b.turn_running);
    const behindCount = s.bindings.reduce((acc, b) => acc + Number(b.unsynced_peer_events || 0), 0);
    if (s.lock?.locked && s.lock.lease) {
      const who = harnessShortTag(s.lock.lease.holder_app);
      top.appendChild(el('span', 'pill pill-locked', `🔒 ${who}`));
    } else if (codexRunning) {
      top.appendChild(el('span', 'pill pill-locked', '🔒 Codex'));
    } else if (codexTabOpen && behindCount > 0) {
      top.appendChild(el('span', 'pill pill-muted', 'Tab Open'));
    }
    btn.appendChild(top);

    const meta = el('div', 'card-meta');
    meta.appendChild(el('span', 'pill pill-muted', `Synced · ${s.bindings.length}`));
    if (behindCount > 0) {
      meta.appendChild(
        el(
          'span',
          'pill pill-behind',
          codexTabOpen ? `↻ ${behindCount} on tab switch` : `↻ ${behindCount} pending`,
        ),
      );
    }
    if ((s.pending_queue_count || 0) > 0) {
      meta.appendChild(el('span', 'pill pill-locked', `⏳ ${s.pending_queue_count} queued`));
    }
    meta.appendChild(el('span', '', relTime(s.updated_at_ms)));
    btn.appendChild(meta);
    btn.addEventListener('click', () => selectSession({ mode: 'shared', sharedId: s.shared_id }));
    return btn;
  }

  const item = entry.item;
  if (
    selection?.mode === 'standalone' &&
    selection.appKind === item.app_kind &&
    selection.nativeId === item.native_id
  ) {
    btn.classList.add('selected');
  }
  const top = el('div', 'card-top');
  const titleWrap = el('div', 'card-title-wrap');
  titleWrap.appendChild(createOriginIcons([item.app_kind], true));
  titleWrap.appendChild(el('span', 'card-title', cleanDisplayTitle(item.title)));
  top.appendChild(titleWrap);
  if (item.native_active) {
    top.appendChild(el('span', 'pill pill-locked', 'Active'));
  }
  btn.appendChild(top);

  const meta = el('div', 'card-meta');
  meta.appendChild(el('span', 'mono', `#${shortId(item.native_id)}`));
  meta.appendChild(el('span', '', relTime(item.updated_at_ms)));
  btn.appendChild(meta);
  btn.addEventListener('click', () =>
    selectSession({ mode: 'standalone', appKind: item.app_kind, nativeId: item.native_id }),
  );
  return btn;
}

const $ = <T extends HTMLElement>(id: string) => document.getElementById(id) as T;
const workspaceEl = $<HTMLDivElement>('workspace');
const workspaceFilterEl = $<HTMLSelectElement>('workspace-filter');
const sessionListEl = $<HTMLDivElement>('session-list');
const emptyStageEl = $<HTMLDivElement>('empty-stage');
const detailStageEl = $<HTMLElement>('detail-stage');
const detailTitleEl = $<HTMLHeadingElement>('detail-title');
const detailPeersEl = $<HTMLDivElement>('detail-peers');
const lockBarEl = $<HTMLDivElement>('lock-bar');
const lockTextEl = $<HTMLSpanElement>('lock-text');
const lockActionsEl = $<HTMLDivElement>('lock-actions');
const queueStripEl = $<HTMLDivElement>('queue-strip');
const continuityStripEl = $<HTMLDivElement>('continuity-strip');
const timelineFilterInputEl = $<HTMLInputElement>('timeline-filter-input');
const chatOnlyBtn = $<HTMLButtonElement>('btn-chat-only');
const exportMdBtn = $<HTMLButtonElement>('btn-export-md');
const timelineEl = $<HTMLDivElement>('timeline');
const dockTargetsEl = $<HTMLDivElement>('dock-targets');
const promptInput = $<HTMLTextAreaElement>('prompt-input');
const btnResumeTask = $<HTMLButtonElement>('btn-resume-task');
const dockFeedback = $<HTMLParagraphElement>('dock-feedback');
const dockExtras = $<HTMLDivElement>('dock-extras');
const devicePill = $<HTMLSpanElement>('device-pill');
const btnSyncNow = $<HTMLButtonElement>('btn-sync-now');
const autoSyncToggle = $<HTMLInputElement>('auto-sync-toggle');
const autoSyncPill = $<HTMLLabelElement>('autosync-pill');
const autoSyncSub = $<HTMLSpanElement>('autosync-sub');
const autoSyncDetail = $<HTMLSpanElement>('autosync-detail');
const autoSyncStatusLine = $<HTMLDivElement>('autosync-status-line');
const agyPushModeSelect = $<HTMLSelectElement>('agy-push-mode-select');
const connPill = $<HTMLSpanElement>('conn-pill');
const modeSubtitle = $<HTMLParagraphElement>('mode-subtitle');
const pairDialog = $<HTMLDialogElement>('pair-dialog');
const projectSyncDialog = $<HTMLDialogElement>('project-sync-dialog');
const lockDialog = $<HTMLDialogElement>('lock-dialog');
const tidyDialog = $<HTMLDialogElement>('tidy-dialog');
const deleteDialog = $<HTMLDialogElement>('delete-dialog');
const hideTinyBtn = $<HTMLButtonElement>('btn-hide-tiny');

// ------------------------------------------------------------------
// Utilities
// ------------------------------------------------------------------

const UUID_V7_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;

function shortId(id: string): string {
  if (!id) return 'unknown';
  const s = id.trim();
  if (s.length === 36 && UUID_V7_RE.test(s)) {
    return `${s.slice(0, 4)}-${s.slice(-4)}`;
  }
  return s.slice(0, 8);
}

function baseName(p: string): string {
  if (!p) return '';
  const segs = p.replace(/\/+$/, '').split('/');
  return segs[segs.length - 1] || p;
}

function relTime(ms: number): string {
  if (!ms) return '';
  const diffSec = Math.max(0, Math.floor((Date.now() - ms) / 1000));
  if (diffSec < 60) return `${diffSec}s ago`;
  if (diffSec < 3600) return `${Math.floor(diffSec / 60)}m ago`;
  if (diffSec < 86400) return `${Math.floor(diffSec / 3600)}h ago`;
  return new Date(ms).toLocaleDateString();
}

function showToast(msg: string): void {
  const area = $('toast-area');
  const el = document.createElement('div');
  el.className = 'toast';
  el.textContent = msg;
  area.appendChild(el);
  window.setTimeout(() => el.remove(), 3400);
}

function el<K extends keyof HTMLElementTagNameMap>(
  tag: K,
  className?: string,
  text?: string,
): HTMLElementTagNameMap[K] {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function legacyClipboardCopy(text: string): boolean {
  const prevFocus = document.activeElement as HTMLElement | null;
  const field = Object.assign(document.createElement('textarea'), { value: text });
  field.setAttribute('readonly', '');
  field.style.cssText = 'position:fixed;inset-block-start:0;opacity:0;pointer-events:none';
  document.body.append(field);
  field.select();
  try {
    return document.execCommand('copy');
  } catch {
    return false;
  } finally {
    field.remove();
    prevFocus?.focus({ preventScroll: true });
  }
}

async function writeTextToClipboard(text: string): Promise<boolean> {
  if (!text) return false;
  try {
    if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // Sandboxed iframe clipboard policy fallback
  }
  return legacyClipboardCopy(text);
}

function reportCopyButtonState(button: HTMLButtonElement, ok: boolean): void {
  const tip = button.nextElementSibling as HTMLElement | null;
  const prevTimer = copyFeedbackTimers.get(button);
  if (prevTimer !== undefined) window.clearTimeout(prevTimer);
  button.removeAttribute('data-copied');
  button.removeAttribute('data-failed');
  let msg = ok ? 'Copied' : 'Copy failed';
  if (msg === lastCopyAnnouncement) msg += '\u00A0';
  lastCopyAnnouncement = msg;
  if (tip) tip.textContent = '';
  void button.offsetWidth;
  button.setAttribute(ok ? 'data-copied' : 'data-failed', '');
  window.requestAnimationFrame(() => {
    if (tip) tip.textContent = msg;
  });
  const tid = window.setTimeout(() => {
    button.removeAttribute('data-copied');
    button.removeAttribute('data-failed');
    if (tip) tip.textContent = '';
  }, 1800);
  copyFeedbackTimers.set(button, tid);
}

function createCopyButton(getText: () => string, ariaLabel: string): HTMLSpanElement {
  const wrap = el('span', 'copy-wrap');
  const btn = el('button', 'copy-button');
  btn.type = 'button';
  btn.setAttribute('aria-label', ariaLabel);
  const icoCopy = document.createElementNS(SVG_NS, 'svg');
  icoCopy.setAttribute('aria-hidden', 'true');
  icoCopy.setAttribute('class', 'ico-copy');
  const useCopy = document.createElementNS(SVG_NS, 'use');
  useCopy.setAttribute('href', '#icon-copy');
  icoCopy.appendChild(useCopy);

  const icoCheck = document.createElementNS(SVG_NS, 'svg');
  icoCheck.setAttribute('aria-hidden', 'true');
  icoCheck.setAttribute('class', 'ico-check');
  const useCheck = document.createElementNS(SVG_NS, 'use');
  useCheck.setAttribute('href', '#icon-check');
  icoCheck.appendChild(useCheck);

  btn.append(icoCopy, icoCheck);
  const tip = el('span', 'copy-tip');
  tip.setAttribute('role', 'status');
  btn.addEventListener('click', async (ev) => {
    ev.stopPropagation();
    const ok = await writeTextToClipboard(getText());
    reportCopyButtonState(btn, ok);
  });
  wrap.append(btn, tip);
  return wrap;
}

function appendInlineMarkdown(parent: HTMLElement, text: string): void {
  const tokenRe = /(`[^`\n]+`|\*\*[^*\n]+\*\*|\[[^\]\n]+\]\((?:https?:\/\/|file:\/\/\/|conversation:\/\/)[^)\s]+\))/g;
  let lastIdx = 0;
  let m: RegExpExecArray | null;
  while ((m = tokenRe.exec(text)) !== null) {
    if (m.index > lastIdx) {
      parent.appendChild(document.createTextNode(text.slice(lastIdx, m.index)));
    }
    const tok = m[0];
    if (tok.startsWith('`') && tok.endsWith('`')) {
      parent.appendChild(el('code', 'md-inline-code', tok.slice(1, -1)));
    } else if (tok.startsWith('**') && tok.endsWith('**')) {
      parent.appendChild(el('strong', '', tok.slice(2, -2)));
    } else if (tok.startsWith('[')) {
      const lm = tok.match(/^\[([^\]\n]+)\]\(((?:https?:\/\/|file:\/\/\/|conversation:\/\/)[^)\s]+)\)$/);
      if (lm) {
        const label = lm[1];
        const url = lm[2];
        const a = el('a', 'md-link', label);
        a.href = url;
        if (url.startsWith('http://') || url.startsWith('https://')) {
          a.target = '_blank';
          a.rel = 'noopener noreferrer';
        } else {
          a.classList.add('md-file-link');
          const cleanTarget = (() => {
            try {
              return decodeURIComponent(url.replace(/^file:\/\//, ''));
            } catch {
              return url;
            }
          })();
          a.title = `Click to copy: ${cleanTarget}`;
          a.addEventListener('click', async (ev) => {
            ev.preventDefault();
            const ok = await writeTextToClipboard(cleanTarget);
            showToast(ok ? `Copied "${baseName(cleanTarget) || cleanTarget}"` : 'Clipboard copy failed');
          });
        }
        parent.appendChild(a);
      } else {
        parent.appendChild(document.createTextNode(tok));
      }
    } else {
      parent.appendChild(document.createTextNode(tok));
    }
    lastIdx = m.index + tok.length;
  }
  if (lastIdx < text.length) {
    parent.appendChild(document.createTextNode(text.slice(lastIdx)));
  }
}

const MD_TABLE_SEP_RE = /^\s*\|?(?:\s*:?-{3,}:?\s*\|)+\s*(?::?-{3,}:?\s*\|?)?\s*$/;

function splitMarkdownTableCells(rawLine: string): string[] {
  let trimmed = rawLine.trim();
  if (trimmed.startsWith('|')) trimmed = trimmed.slice(1);
  if (trimmed.endsWith('|')) trimmed = trimmed.slice(0, -1);
  return trimmed.split('|').map((c) => c.trim());
}

function renderMarkdownSegment(
  container: HTMLElement,
  md: string,
  keyPrefix: string,
  openKeys: Set<string>,
): void {
  const lines = md.replace(/\r\n/g, '\n').split('\n');
  let i = 0;
  let blockIdx = 0;

  while (i < lines.length) {
    const line = lines[i];
    if (!line.trim()) {
      i++;
      continue;
    }

    // Fenced code block: ```lang ... ```
    const fenceMatch = line.match(/^\s*```([\w.+-]*)\s*$/);
    if (fenceMatch) {
      const lang = fenceMatch[1] || '';
      const codeLines: string[] = [];
      i++;
      while (i < lines.length && !/^\s*```\s*$/.test(lines[i])) {
        codeLines.push(lines[i]);
        i++;
      }
      if (i < lines.length) i++;
      const codeText = codeLines.join('\n');
      const box = el('div', 'md-code-block copyable');
      if (lang) {
        box.appendChild(el('span', 'md-code-lang', lang));
      }
      box.appendChild(createCopyButton(() => codeText, `Copy ${lang || 'code'} snippet`));
      const pre = el('pre', 'md-pre');
      pre.tabIndex = 0;
      pre.appendChild(el('code', '', codeText));
      box.appendChild(pre);
      container.appendChild(box);
      blockIdx++;
      continue;
    }

    // GFM Pipe Table (accessible scrollable region + sticky headers per Modern Web Guidance responsive-table)
    if (line.includes('|') && i + 1 < lines.length && MD_TABLE_SEP_RE.test(lines[i + 1])) {
      const headers = splitMarkdownTableCells(line);
      const sepCells = splitMarkdownTableCells(lines[i + 1]);
      if (headers.length >= 2) {
        const aligns: Array<'left' | 'center' | 'right'> = headers.map((_, idx) => {
          const s = (sepCells[idx] || '').trim();
          if (s.startsWith(':') && s.endsWith(':')) return 'center';
          if (s.endsWith(':')) return 'right';
          return 'left';
        });
        i += 2;
        const bodyRows: string[][] = [];
        while (i < lines.length && lines[i].trim() && lines[i].includes('|') && !/^\s*```/.test(lines[i])) {
          bodyRows.push(splitMarkdownTableCells(lines[i]));
          i++;
        }
        const wrap = el('div', 'md-table-wrap');
        wrap.tabIndex = 0;
        wrap.setAttribute('role', 'region');
        wrap.setAttribute('aria-label', headers.filter(Boolean).slice(0, 3).join(' · ') || 'Data table');
        const table = el('table', 'md-table');
        const thead = el('thead');
        const headTr = el('tr');
        headers.forEach((h, colIdx) => {
          const th = el('th');
          th.scope = 'col';
          if (aligns[colIdx] !== 'left') th.style.textAlign = aligns[colIdx];
          appendInlineMarkdown(th, h);
          headTr.appendChild(th);
        });
        thead.appendChild(headTr);
        table.appendChild(thead);

        const tbody = el('tbody');
        for (const rCells of bodyRows) {
          const tr = el('tr');
          headers.forEach((hLabel, colIdx) => {
            const cellVal = rCells[colIdx] ?? '';
            const td = el('td');
            if (hLabel) td.dataset.label = hLabel;
            if (aligns[colIdx] !== 'left') td.style.textAlign = aligns[colIdx];
            appendInlineMarkdown(td, cellVal);
            tr.appendChild(td);
          });
          tbody.appendChild(tr);
        }
        table.appendChild(tbody);
        wrap.appendChild(table);
        container.appendChild(wrap);
        blockIdx++;
        continue;
      }
    }

    // Heading: # .. ####
    const hMatch = line.match(/^(#{1,4})\s+(.+)$/);
    if (hMatch) {
      const lvl = Math.min(4, hMatch[1].length);
      const tag = (`h${lvl + 1}` as 'h2' | 'h3' | 'h4' | 'h5');
      const hNode = el(tag, 'md-heading');
      appendInlineMarkdown(hNode, hMatch[2].trim());
      container.appendChild(hNode);
      i++;
      continue;
    }

    // Blockquote: > ...
    if (/^\s*>\s?/.test(line)) {
      const qLines: string[] = [];
      while (i < lines.length && /^\s*>\s?/.test(lines[i])) {
        qLines.push(lines[i].replace(/^\s*>\s?/, ''));
        i++;
      }
      const bq = el('blockquote', 'md-quote');
      appendInlineMarkdown(bq, qLines.join('\n'));
      container.appendChild(bq);
      continue;
    }

    // Unordered or ordered list
    const isUl = /^\s*[-*]\s+/.test(line);
    const isOl = /^\s*\d+\.\s+/.test(line);
    if (isUl || isOl) {
      const listEl = el(isUl ? 'ul' : 'ol', 'md-list');
      const itemRe = isUl ? /^\s*[-*]\s+(.*)$/ : /^\s*\d+\.\s+(.*)$/;
      while (i < lines.length) {
        const lm = lines[i].match(itemRe);
        if (!lm) break;
        const li = el('li', '');
        appendInlineMarkdown(li, lm[1]);
        listEl.appendChild(li);
        i++;
      }
      container.appendChild(listEl);
      continue;
    }

    // Standard paragraph (coalesce consecutive plain lines)
    const pLines: string[] = [];
    while (
      i < lines.length &&
      lines[i].trim() &&
      !/^\s*```/.test(lines[i]) &&
      !/^(#{1,4})\s+/.test(lines[i]) &&
      !/^\s*>\s?/.test(lines[i]) &&
      !/^\s*(?:[-*]|\d+\.)\s+/.test(lines[i]) &&
      !(lines[i].includes('|') && i + 1 < lines.length && MD_TABLE_SEP_RE.test(lines[i + 1]))
    ) {
      pLines.push(lines[i]);
      i++;
    }
    const p = el('p', 'event-body');
    pLines.forEach((pln, idx) => {
      if (idx > 0) p.appendChild(document.createElement('br'));
      appendInlineMarkdown(p, pln);
    });
    container.appendChild(p);
    void keyPrefix;
    void openKeys;
    void blockIdx;
  }
}

function renderSafeEventBody(contentMd: string, eventSeq: number, openKeys: Set<string>): HTMLElement {
  const wrap = el('div', 'event-rich-body');
  // Extract safe <details><summary>...</summary>...</details> execution disclosures (emitted by Codex adapter)
  const detailsRe = /<details>\s*<summary>([\s\S]*?)<\/summary>\s*([\s\S]*?)<\/details>/gi;
  let lastIdx = 0;
  let detIdx = 0;
  let m: RegExpExecArray | null;
  while ((m = detailsRe.exec(contentMd)) !== null) {
    const before = contentMd.slice(lastIdx, m.index).trim();
    if (before) {
      renderMarkdownSegment(wrap, before, `ev-${eventSeq}-pre-${detIdx}`, openKeys);
    }
    const sumText = m[1].replace(/<\/?[^>]+>/g, '').trim() || 'Execution details';
    const bodyText = m[2].trim();
    const dKey = `ev-${eventSeq}-det-${detIdx}`;
    const det = el('details', 'tool-details');
    det.dataset.disclosureKey = dKey;
    if (openKeys.has(dKey)) det.open = true;
    det.appendChild(el('summary', '', sumText));
    const inner = el('div', 'tool-details-body');
    renderMarkdownSegment(inner, bodyText, dKey, openKeys);
    det.appendChild(inner);
    wrap.appendChild(det);
    detIdx++;
    lastIdx = m.index + m[0].length;
  }
  const tail = contentMd.slice(lastIdx).trim();
  if (tail) {
    renderMarkdownSegment(wrap, tail, `ev-${eventSeq}-tail`, openKeys);
  }
  return wrap;
}

// ------------------------------------------------------------------
// Rendering: Session List
// ------------------------------------------------------------------

function renderAutoSyncUI(): void {
  const on = Boolean(autoSyncState.enabled);
  const running = Boolean(autoSyncState.running);
  autoSyncToggle.checked = on;
  autoSyncToggle.setAttribute('aria-checked', String(on));
  autoSyncPill.classList.toggle('is-on', on);
  autoSyncStatusLine.classList.toggle('is-syncing', running);
  if (autoSyncState.agy_live_push_mode && agyPushModeSelect.value !== autoSyncState.agy_live_push_mode) {
    agyPushModeSelect.value = autoSyncState.agy_live_push_mode;
  }

  if (running) {
    autoSyncSub.textContent = 'SYNCING…';
  } else if (on) {
    autoSyncSub.textContent = `ON · ${Math.round(autoSyncState.interval_sec || 20)}s`;
  } else {
    autoSyncSub.textContent = 'OFF';
  }

  const sm = autoSyncState.last_summary || {};
  const lastMs = autoSyncState.last_run_ms || 0;
  if (running) {
    autoSyncDetail.textContent = 'Auto-Sync sweep running across shared projects & sessions…';
  } else if (on && lastMs > 0) {
    const counts = `projects ${sm.projects_checked ?? 0} · →Codex ${sm.to_codex ?? 0} · →AGY ${sm.to_antigravity ?? 0}`;
    autoSyncDetail.textContent = `Auto-Sync ON · last synced ${relTime(lastMs)} (${counts})`;
  } else if (on) {
    autoSyncDetail.textContent = `Auto-Sync ON · syncing projects & sessions every ${Math.round(autoSyncState.interval_sec || 20)}s`;
  } else if (lastMs > 0) {
    autoSyncDetail.textContent = `Auto-Sync OFF · last sweep ${relTime(lastMs)}`;
  } else {
    autoSyncDetail.textContent = 'Auto-Sync OFF — toggle ON to sync all projects & chats automatically';
  }

  const emptyBtn = document.getElementById('btn-empty-autosync') as HTMLButtonElement | null;
  if (emptyBtn) {
    emptyBtn.textContent = on ? 'Auto-Sync Active (Run Sweep)' : 'Enable Auto-Sync';
  }
}

function renderCounts(): void {
  $('cnt-shared').textContent = String(stateData.shared_sessions.length);
  $('cnt-projects').textContent = String(projectsCache.length);
  $('cnt-codex').textContent = String(stateData.codex_threads.length);
  $('cnt-agy').textContent = String(stateData.antigravity_conversations.length);
  $('stat-projects').textContent = String(projectsCache.length);
  $('stat-shared').textContent = String(stateData.shared_sessions.length);
  $('stat-locks').textContent = String(stateData.summary?.locked_count ?? 0);
  renderAutoSyncUI();

  const rem = stateData.remote;
  const devs = stateData.devices || [];
  if (rem) {
    const devName = rem.local_device?.device_name || 'Local';
    const onlineCount = devs.filter((d) => d.online).length || 1;
    const modeTag = rem.mode === 'hub' ? 'Hub' : rem.mode === 'spoke' ? 'Spoke' : rem.has_folder_sync ? 'Folder' : 'Local';
    devicePill.textContent = devs.length > 1 ? `${devName} · ${modeTag} (${onlineCount}/${devs.length})` : `${devName} · ${modeTag}`;
    devicePill.title = devs.map((d) => `${d.device_name} [${d.role}${d.online ? ', online' : ', offline'}]`).join('\n');
    const canSync = rem.mode === 'spoke' || Boolean(rem.has_folder_sync);
    btnSyncNow.classList.toggle('hidden', !canSync);
  }
}

const SVG_NS = 'http://www.w3.org/2000/svg';
const TITLE_BADGE_STRIP_RE = /^(?:(?:\[(?:Codex·AGY|AGY·Codex|Codex\+AGY|Codex|AGY|CX·AG|CX|AG)\])|[\s🟢🟣❖✦✧◆◈⌘⬡▲△⇄↔️•·])+/i;

function cleanDisplayTitle(raw: string): string {
  const s = (raw || '').trim();
  const stripped = s.replace(TITLE_BADGE_STRIP_RE, '').trim();
  return stripped || s;
}

function hydrateStaticAppIcons(): void {
  const slots: Array<[string, AppKind]> = [
    ['.app-icon-codex', 'codex'],
    ['.app-icon-agy', 'antigravity'],
  ];
  for (const [selector, kind] of slots) {
    const src = realAppIcons[kind];
    if (!src) continue;
    for (const host of document.querySelectorAll<HTMLElement>(selector)) {
      if (host.querySelector('img.real-app-icon')) continue;
      const img = document.createElement('img');
      img.className = 'real-app-icon';
      img.src = src;
      img.alt = '';
      img.decoding = 'async';
      host.replaceChildren(img);
      host.classList.add('has-real-icon');
    }
  }
}

function harnessLabel(kind: AppKind): string {
  if (kind === 'codex') return 'Codex';
  if (kind === 'antigravity') return 'Antigravity';
  return harnessSpecs[kind]?.display_name || harnessSpecs[kind]?.short_tag || kind;
}

function harnessShortTag(kind: AppKind): string {
  if (kind === 'codex') return 'Codex';
  if (kind === 'antigravity') return 'AGY';
  return harnessSpecs[kind]?.short_tag || kind;
}

function harnessPillClass(kind: AppKind): string {
  if (kind === 'codex') return 'pill pill-codex';
  if (kind === 'antigravity') return 'pill pill-agy';
  return 'pill pill-custom';
}

function renderDockTargets(): void {
  const extraKinds = Object.keys(harnessSpecs).filter((k) => k !== 'codex' && k !== 'antigravity');
  const desiredKinds: AppKind[] = ['codex', 'antigravity', ...extraKinds];
  const existing = Array.from(dockTargetsEl.querySelectorAll<HTMLButtonElement>('.target-btn')).map(
    (b) => b.dataset.target || '',
  );
  if (existing.length === desiredKinds.length && existing.every((k, i) => k === desiredKinds[i])) {
    return;
  }
  dockTargetsEl.replaceChildren();
  for (const kind of desiredKinds) {
    const btn = el('button', `target-btn${targetApp === kind ? ' active' : ''}`);
    btn.type = 'button';
    btn.dataset.target = kind;
    btn.appendChild(createAppSvgIcon(kind, true));
    btn.appendChild(el('span', '', `Continue in ${kind === 'antigravity' ? 'Antigravity' : harnessLabel(kind)}`));
    btn.addEventListener('click', () => setTargetApp(kind));
    dockTargetsEl.appendChild(btn);
  }
}

function syncHarnessSpecs(specs?: HarnessSpecInfo[]): void {
  if (!Array.isArray(specs)) return;
  for (const sp of specs) {
    if (sp && sp.kind) {
      harnessSpecs[sp.kind] = sp;
    }
  }
  renderDockTargets();
}

async function loadRealAppIcons(): Promise<void> {
  try {
    const health = await callBackend('bridge_health', {});
    syncHarnessSpecs(health?.harnesses);
    const icons = health?.app_icons;
    if (icons && typeof icons === 'object') {
      let updated = false;
      if (typeof icons.codex === 'string' && icons.codex.startsWith('data:image/')) {
        realAppIcons.codex = icons.codex;
        updated = true;
      }
      if (typeof icons.antigravity === 'string' && icons.antigravity.startsWith('data:image/')) {
        realAppIcons.antigravity = icons.antigravity;
        updated = true;
      }
      if (updated) {
        hydrateStaticAppIcons();
        renderDockTargets();
        renderList();
      }
    }
  } catch {
    // Graceful fallback to inline SVG icons
  }
}

function createAppSvgIcon(kind: AppKind, small = false): HTMLSpanElement {
  if (kind !== 'codex' && kind !== 'antigravity') {
    const spec = harnessSpecs[kind];
    const wrap = el('span', `app-icon app-icon-custom${small ? ' app-icon-sm' : ''}`);
    wrap.title = spec?.display_name || kind;
    if (spec?.accent_color) {
      wrap.style.setProperty('--harness-accent', spec.accent_color);
    }
    const glyphTxt = spec?.glyph || (spec?.short_tag || kind).slice(0, 2).toUpperCase();
    wrap.appendChild(el('span', 'app-icon-glyph', glyphTxt));
    return wrap;
  }
  const realSrc = realAppIcons[kind];
  const wrap = el(
    'span',
    `app-icon app-icon-${kind === 'codex' ? 'codex' : 'agy'}${small ? ' app-icon-sm' : ''}${realSrc ? ' has-real-icon' : ''}`,
  );
  wrap.title = kind === 'codex' ? 'OpenAI Codex' : 'Google Antigravity';
  if (realSrc) {
    const img = document.createElement('img');
    img.className = 'real-app-icon';
    img.src = realSrc;
    img.alt = '';
    img.decoding = 'async';
    wrap.appendChild(img);
    return wrap;
  }
  const svg = document.createElementNS(SVG_NS, 'svg');
  svg.setAttribute('aria-hidden', 'true');
  const use = document.createElementNS(SVG_NS, 'use');
  use.setAttribute('href', kind === 'codex' ? '#icon-codex' : '#icon-agy');
  svg.appendChild(use);
  wrap.appendChild(svg);
  return wrap;
}

function createOriginIcons(apps: AppKind[], small = false): HTMLSpanElement {
  const unique = Array.from(new Set(apps.filter(Boolean)));
  const ordered: AppKind[] = [];
  if (unique.includes('codex')) ordered.push('codex');
  if (unique.includes('antigravity')) ordered.push('antigravity');
  for (const k of unique) {
    if (k !== 'codex' && k !== 'antigravity') ordered.push(k);
  }
  const wrap = el('span', `origin-icons${ordered.length > 1 ? ' dual' : ''}`);
  for (const k of ordered) {
    wrap.appendChild(createAppSvgIcon(k, small));
  }
  wrap.title =
    ordered.length > 1
      ? `Edited across ${ordered.map((k) => harnessLabel(k)).join(' & ')}`
      : ordered.length === 1
        ? harnessLabel(ordered[0])
        : 'Session';
  return wrap;
}

function activeProjectRoots(): Set<string> | null {
  if (!selectedProjectKey) return null;
  const proj = projectsCache.find((p) => p.project_key === selectedProjectKey || p.workspace_path === selectedProjectKey);
  if (!proj) return new Set([selectedProjectKey]);
  return new Set(proj.workspace_paths && proj.workspace_paths.length > 0 ? proj.workspace_paths : [proj.workspace_path]);
}

function renderWorkspaceFilter(): void {
  const prev = selectedProjectKey;
  workspaceFilterEl.replaceChildren(new Option('All Projects / Workspaces', ''));
  for (const p of projectsCache) {
    const title = p.names_differ ? `${p.codex_name} / ${p.agy_name}` : p.display_name || p.name;
    const label = `${title} (CX ${p.codex_count} · AG ${p.antigravity_count} · Shared ${p.shared_count})`;
    workspaceFilterEl.appendChild(new Option(label, p.project_key));
  }
  workspaceFilterEl.value = prev;
}

function renderList(): void {
  renderCounts();
  const prevScrollTop = sessionListEl.scrollTop;
  sessionListEl.replaceChildren();
  const restoreRailScroll = () => {
    if (prevScrollTop > 0) sessionListEl.scrollTop = prevScrollTop;
  };
  const q = searchTerm.trim().toLowerCase();
  const filterRoots = activeProjectRoots();

  if (activeTab === 'projects') {
    let hiddenOldOrTiny = 0;
    const projs = projectsCache.filter((p) => {
      if (selectedProjectKey && p.project_key !== selectedProjectKey) return false;
      if (q) {
        const nameMatch =
          (p.display_name || '').toLowerCase().includes(q) ||
          (p.codex_name || '').toLowerCase().includes(q) ||
          (p.agy_name || '').toLowerCase().includes(q) ||
          (p.workspace_paths || [p.workspace_path]).some((r) => r.toLowerCase().includes(q));
        if (nameMatch) return true;
        return getProjectSessions(p, q).length > 0;
      }
      const visibleCount = getProjectSessions(p, '').length;
      if (!selectedProjectKey && timeFilterDays > 0 && visibleCount === 0) {
        hiddenOldOrTiny++;
        return false;
      }
      if (!selectedProjectKey && hideTinyProjects && visibleCount <= 1 && (p.shared_count || 0) === 0) {
        hiddenOldOrTiny++;
        return false;
      }
      return true;
    });
    if (projs.length === 0) {
      sessionListEl.appendChild(
        el(
          'p',
          'card-meta',
          hiddenOldOrTiny > 0
            ? `No projects in current filter (${hiddenOldOrTiny} older/1-chat project(s) hidden — click "All" or toggle "Hide 1-chat").`
            : 'No shared or local projects detected yet.',
        ),
      );
      return;
    }

    const toolbar = el('div', 'folder-toolbar');
    const hiddenHint = hiddenOldOrTiny > 0 ? ` · ${hiddenOldOrTiny} hidden` : '';
    toolbar.appendChild(el('span', 'folder-toolbar-hint', `${projs.length} project(s)${hiddenHint}`));
    const toggleAllBtn = el('button', 'btn btn-ghost btn-xs');
    toggleAllBtn.type = 'button';
    toolbar.appendChild(toggleAllBtn);
    sessionListEl.appendChild(toolbar);

    const projDetailsList: Array<{ key: string; det: HTMLDetailsElement }> = [];
    const syncProjToggleLabel = () => {
      const allOpen = projDetailsList.length > 0 && projDetailsList.every((x) => x.det.open);
      toggleAllBtn.setAttribute('aria-expanded', String(allOpen));
      toggleAllBtn.textContent = allOpen ? 'Collapse all' : 'Expand all';
    };

    for (let idx = 0; idx < projs.length; idx++) {
      const p = projs[idx];
      const nameMatchesQ =
        !q ||
        (p.display_name || '').toLowerCase().includes(q) ||
        (p.codex_name || '').toLowerCase().includes(q) ||
        (p.agy_name || '').toLowerCase().includes(q);
      const projSessions = getProjectSessions(p, nameMatchesQ ? '' : q);

      const projDet = document.createElement('details');
      projDet.className = `project-folder${selectedProjectKey === p.project_key ? ' active-project' : ''}`;
      if (projectOpenState[p.project_key] === undefined) {
        projectOpenState[p.project_key] = idx === 0 || Boolean(selectedProjectKey) || Boolean(q);
      }
      projDet.open = Boolean(q) || projectOpenState[p.project_key];

      const summary = document.createElement('summary');
      summary.className = 'project-folder-summary';
      const projApps: AppKind[] =
        p.contributing_apps && p.contributing_apps.length > 0 ? p.contributing_apps : ['codex', 'antigravity'];
      summary.appendChild(createOriginIcons(projApps, true));
      const labelText =
        p.names_differ && p.codex_name && p.agy_name
          ? `${p.codex_name} / ${p.agy_name}`
          : p.display_name || p.name;
      summary.appendChild(el('span', 'folder-label', labelText));
      summary.appendChild(el('span', 'folder-count', String(projSessions.length)));
      projDet.appendChild(summary);

      projDet.addEventListener('toggle', () => {
        projectOpenState[p.project_key] = projDet.open;
        syncProjToggleLabel();
      });

      const metaRow = el('div', 'project-folder-meta-row');
      const pills = el('div', 'card-meta');
      pills.appendChild(el('span', 'pill pill-muted', `${projSessions.length} conversation(s)`));
      if (p.shared_count > 0) {
        pills.appendChild(el('span', 'pill pill-muted', `${p.shared_count} synced`));
      }
      metaRow.appendChild(pills);

      const syncBtn = el('button', 'btn btn-ghost btn-xs', '⇄ Sync');
      syncBtn.type = 'button';
      syncBtn.title = `Share & sync conversations in ${p.display_name || p.name}`;
      syncBtn.addEventListener('click', async (ev) => {
        ev.stopPropagation();
        syncBtn.disabled = true;
        showToast(`Syncing project ${p.display_name || p.name}…`);
        try {
          const res = await callBackend('bridge_sync_project', {
            project_key: p.project_key,
            workspace_path: p.workspace_path,
            direction: 'both',
            limit: 15,
          });
          if (res?.ok) {
            const sm = res.summary || {};
            showToast(`Synced ${p.display_name}: →Codex ${sm.to_codex || 0}, →AGY ${sm.to_antigravity || 0}, refreshed ${sm.refreshed || 0}`);
            await refreshAll();
          } else {
            showToast(res?.error || 'Project sync failed');
          }
        } finally {
          syncBtn.disabled = false;
        }
      });
      metaRow.appendChild(syncBtn);
      projDet.appendChild(metaRow);

      // Conversations directly inside each project, sorted chronologically (no app-source sub-folders)
      const bodyWrap = el('div', 'project-folder-buckets');
      if (projSessions.length === 0) {
        bodyWrap.appendChild(el('p', 'project-bucket-empty', 'No conversations in current time window.'));
      } else {
        const listBody = el('div', 'folder-body');
        for (const entry of projSessions) {
          listBody.appendChild(buildProjectSessionButton(entry));
        }
        bodyWrap.appendChild(listBody);
      }

      const roots = p.workspace_paths && p.workspace_paths.length > 0 ? p.workspace_paths : [p.workspace_path];
      const rootBox = el('div', 'project-roots');
      for (const r of roots.slice(0, 2)) {
        if (r) rootBox.appendChild(el('span', '', r));
      }
      if (roots.length > 2) rootBox.appendChild(el('span', '', `+${roots.length - 2} more path(s)`));
      bodyWrap.appendChild(rootBox);

      projDet.appendChild(bodyWrap);
      sessionListEl.appendChild(projDet);
      projDetailsList.push({ key: p.project_key, det: projDet });
    }

    syncProjToggleLabel();
    toggleAllBtn.addEventListener('click', () => {
      const expand = toggleAllBtn.getAttribute('aria-expanded') !== 'true';
      for (const item of projDetailsList) {
        projectOpenState[item.key] = expand;
        item.det.open = expand;
      }
      syncProjToggleLabel();
    });
    restoreRailScroll();
    return;
  }

  if (activeTab === 'shared') {
    const items = stateData.shared_sessions.filter((s) => {
      if (filterRoots && s.workspace_path && !filterRoots.has(s.workspace_path)) return false;
      if (!q && !isWithinTimeWindow(s.updated_at_ms || 0)) return false;
      if (!q) return true;
      return (
        s.title.toLowerCase().includes(q) ||
        s.shared_id.toLowerCase().includes(q) ||
        s.workspace_path.toLowerCase().includes(q)
      );
    });
    if (items.length === 0) {
      sessionListEl.appendChild(
        el('p', 'card-meta', 'No paired sessions yet. Open the Projects tab or click "Sync Project" to share a whole project.'),
      );
      return;
    }

    for (const s of items) {
      const btn = el('button', 'session-card');
      btn.type = 'button';
      if (selection?.mode === 'shared' && selection.sharedId === s.shared_id) {
        btn.classList.add('selected');
      }
      const top = el('div', 'card-top');
      const titleWrap = el('div', 'card-title-wrap');
      titleWrap.appendChild(el('span', 'card-title', cleanDisplayTitle(s.title)));
      top.appendChild(titleWrap);
      if (s.lock?.locked && s.lock.lease) {
        const who = harnessShortTag(s.lock.lease.holder_app);
        const dtag = s.lock.lease.holder_device_name ? `@${s.lock.lease.holder_device_name}` : '';
        top.appendChild(el('span', 'pill pill-locked', `🔒 ${who}${dtag}`));
      }
      btn.appendChild(top);

      const meta = el('div', 'card-meta');
      if (s.workspace_path) {
        meta.appendChild(el('span', 'pill pill-muted', baseName(s.workspace_path)));
      }
      meta.appendChild(el('span', 'mono', `#${shortId(s.shared_id)}`));
      meta.appendChild(el('span', '', relTime(s.updated_at_ms)));
      btn.appendChild(meta);
      btn.addEventListener('click', () => selectSession({ mode: 'shared', sharedId: s.shared_id }));
      sessionListEl.appendChild(btn);
    }
    restoreRailScroll();
    return;
  }

  const nativeList =
    activeTab === 'codex' ? stateData.codex_threads : stateData.antigravity_conversations;
  const filtered = nativeList.filter((item) => {
    if (filterRoots && item.workspace_path && !filterRoots.has(item.workspace_path)) return false;
    if (!q && !isWithinTimeWindow(item.updated_at_ms || 0)) return false;
    if (!q) return true;
    return (
      item.title.toLowerCase().includes(q) ||
      item.native_id.toLowerCase().includes(q) ||
      item.workspace_path.toLowerCase().includes(q)
    );
  });

  if (filtered.length === 0) {
    sessionListEl.appendChild(el('p', 'card-meta', `No ${activeTab} conversations matched.`));
    return;
  }

  for (const item of filtered) {
    const btn = el('button', 'session-card');
    btn.type = 'button';
    const isSelected =
      (selection?.mode === 'standalone' &&
        selection.appKind === item.app_kind &&
        selection.nativeId === item.native_id) ||
      (selection?.mode === 'shared' && item.shared_id && selection.sharedId === item.shared_id);
    if (isSelected) btn.classList.add('selected');

    const top = el('div', 'card-top');
    const titleWrap = el('div', 'card-title-wrap');
    const linkedShared = item.shared_id
      ? stateData.shared_sessions.find((s) => s.shared_id === item.shared_id)
      : undefined;
    const itemApps: AppKind[] =
      linkedShared?.contributing_apps && linkedShared.contributing_apps.length > 0
        ? linkedShared.contributing_apps
        : [item.app_kind];
    titleWrap.appendChild(createOriginIcons(itemApps));
    titleWrap.appendChild(el('span', 'card-title', cleanDisplayTitle(item.title)));
    top.appendChild(titleWrap);
    if (item.shared_id) {
      top.appendChild(el('span', 'pill pill-muted', linkedShared?.origin_badge || '⇄ Linked'));
    } else if (item.native_active) {
      top.appendChild(el('span', 'pill pill-locked', 'Active'));
    }
    btn.appendChild(top);

    const meta = el('div', 'card-meta');
    meta.appendChild(
      el(
        'span',
        item.app_kind === 'codex' ? 'pill pill-codex' : 'pill pill-agy',
        `#${shortId(item.native_id)}`,
      ),
    );
    if (item.model) meta.appendChild(el('span', 'mono', item.model));
    if (item.workspace_path) meta.appendChild(el('span', 'mono', baseName(item.workspace_path)));
    meta.appendChild(el('span', '', relTime(item.updated_at_ms)));
    btn.appendChild(meta);

    btn.addEventListener('click', () => {
      if (item.shared_id) {
        selectSession({ mode: 'shared', sharedId: item.shared_id });
      } else {
        selectSession({ mode: 'standalone', appKind: item.app_kind, nativeId: item.native_id });
      }
    });
    sessionListEl.appendChild(btn);
  }
  restoreRailScroll();
}

// ------------------------------------------------------------------
// Rendering: Timeline & Lock Bar
// ------------------------------------------------------------------

function selectionKey(sel: Selection | null): string {
  if (!sel) return '';
  return sel.mode === 'shared' ? `shared:${sel.sharedId}` : `standalone:${sel.appKind}:${sel.nativeId}`;
}

async function selectSession(sel: Selection): Promise<void> {
  const nextKey = selectionKey(sel);
  const isUserSwitch = nextKey !== lastSelectedKey;
  selection = sel;
  lastSelectedKey = nextKey;
  if (isUserSwitch) {
    lastTimelineFingerprint = '';
    prependedOlderEvents = [];
    hasOlderTimelineEvents = false;
    oldestLoadedSeq = 0;
  }
  workspaceEl.classList.add('has-selection');
  emptyStageEl.classList.add('hidden');
  detailStageEl.classList.remove('hidden');
  renderList();

  // Default handoff target to the opposite app for standalone sessions
  if (sel.mode === 'standalone') {
    setTargetApp(sel.appKind === 'codex' ? 'antigravity' : 'codex');
  }

  if (isUserSwitch) {
    timelineEl.replaceChildren(el('p', 'card-meta', 'Loading timeline…'));
    dockFeedback.textContent = '';
  }

  const args =
    sel.mode === 'shared'
      ? { shared_id: sel.sharedId, limit: 100 }
      : { app_kind: sel.appKind, native_id: sel.nativeId, limit: 100 };
  const data = await callBackend('bridge_read_timeline', args);
  if (!data?.ok) {
    timelineEl.replaceChildren(el('p', 'card-meta', data?.error || 'Failed to load timeline.'));
    return;
  }

  renderDetail(data, isUserSwitch);
}

function mergeUniqueEvents(older: BridgeEvent[], latest: BridgeEvent[]): BridgeEvent[] {
  if (older.length === 0) return latest;
  const seen = new Set<number>(latest.map((e) => e.seq));
  const prefix = older.filter((e) => !seen.has(e.seq));
  return [...prefix, ...latest];
}

async function loadOlderTurns(): Promise<void> {
  if (!selection || selection.mode !== 'shared' || oldestLoadedSeq <= 1) return;
  const prevHeight = timelineEl.scrollHeight;
  const prevScroll = timelineEl.scrollTop;
  const res = await callBackend('bridge_read_timeline', {
    shared_id: selection.sharedId,
    before_seq: oldestLoadedSeq,
    limit: 80,
  });
  if (!res?.ok) {
    showToast(res?.error || 'Could not load earlier turns');
    return;
  }
  const olderBatch = (res.events || []) as BridgeEvent[];
  if (olderBatch.length === 0) {
    hasOlderTimelineEvents = false;
    lastTimelineFingerprint = '';
    renderTimelineCards(false);
    return;
  }
  prependedOlderEvents = mergeUniqueEvents(olderBatch, prependedOlderEvents);
  const allCombined = mergeUniqueEvents(prependedOlderEvents, lastTimelineEvents);
  oldestLoadedSeq = Math.min(...allCombined.map((e) => e.seq));
  hasOlderTimelineEvents = Boolean(res.has_older) && oldestLoadedSeq > 1;
  lastTimelineFingerprint = '';
  renderTimelineCards(false);
  // Preserve exact reading viewport offset after prepending older turns above!
  const addedHeight = timelineEl.scrollHeight - prevHeight;
  timelineEl.scrollTop = Math.max(0, prevScroll + addedHeight);
}

function renderQueueStrip(sharedId: string, queueItems: QueueItem[]): void {
  queueStripEl.replaceChildren();
  if (!sharedId || queueItems.length === 0) {
    queueStripEl.classList.add('hidden');
    return;
  }
  queueStripEl.classList.remove('hidden');

  const head = el('div', 'queue-strip-head');
  head.appendChild(el('span', 'queue-strip-title', `⏳ ${queueItems.length} Queued Follow-Up Message${queueItems.length === 1 ? '' : 's'}`));
  const drainBtn = el('button', 'btn btn-subtle btn-xs', 'Send All Now');
  drainBtn.type = 'button';
  drainBtn.addEventListener('click', async () => {
    drainBtn.disabled = true;
    try {
      const res = await callBackend('bridge_queue_message', { action: 'drain', shared_id: sharedId });
      const cnt = Number(res?.dispatched_count || 0);
      showToast(cnt > 0 ? `Dispatched ${cnt} queued message(s)` : 'Session still busy or waiting for target runtime');
      await refreshAll();
    } finally {
      drainBtn.disabled = false;
    }
  });
  head.appendChild(drainBtn);
  queueStripEl.appendChild(head);

  for (const q of queueItems) {
    const row = el('div', 'queue-item-row');
    row.appendChild(createAppSvgIcon(q.target_app, true));
    const txt = el('span', 'queue-item-text', q.message_text);
    txt.title = q.message_text;
    row.appendChild(txt);
    if (q.error_text) {
      const errBadge = el('span', 'pill pill-behind', 'Deferred');
      errBadge.title = q.error_text;
      row.appendChild(errBadge);
    }
    const cancelBtn = el('button', 'btn btn-ghost btn-xs', '✕');
    cancelBtn.type = 'button';
    cancelBtn.setAttribute('aria-label', `Cancel queued message #${q.id}`);
    cancelBtn.title = 'Remove from queue';
    cancelBtn.addEventListener('click', async () => {
      cancelBtn.disabled = true;
      try {
        await callBackend('bridge_queue_message', { action: 'cancel', queue_id: q.id });
        showToast('Removed queued message');
        await refreshAll();
      } finally {
        cancelBtn.disabled = false;
      }
    });
    row.appendChild(cancelBtn);
    queueStripEl.appendChild(row);
  }
}

function renderDetail(data: any, forceScrollBottom = false): void {
  const sess = data.session || {};
  currentDetailSession = sess;
  const isShared = data.mode === 'shared';
  lastTimelineTitle = cleanDisplayTitle(sess.title || 'Session');
  lastTimelineEvents = data.events || [];
  const combined = mergeUniqueEvents(prependedOlderEvents, lastTimelineEvents);
  oldestLoadedSeq = combined.length > 0 ? Math.min(...combined.map((e) => e.seq)) : 0;
  if (prependedOlderEvents.length === 0) {
    hasOlderTimelineEvents = Boolean(data.has_older);
  }
  detailTitleEl.replaceChildren();
  const detailApps: AppKind[] = isShared
    ? (sess.contributing_apps && sess.contributing_apps.length > 0
        ? sess.contributing_apps
        : Array.from(new Set(((sess.bindings || []) as Binding[]).map((b) => b.app_kind))))
    : [sess.app_kind || (selection?.mode === 'standalone' ? selection.appKind : 'codex')];
  detailTitleEl.appendChild(createOriginIcons(detailApps));
  detailTitleEl.appendChild(el('span', '', lastTimelineTitle));

  // Peer pills (click any binding pill to copy `codex resume <id>` or conversation ID!)
  detailPeersEl.replaceChildren();
  if (isShared) {
    const bindings: Binding[] = sess.bindings || [];
    for (const b of bindings) {
      const cls = `${harnessPillClass(b.app_kind)} pill-clickable`;
      const label = harnessLabel(b.app_kind);
      const dtag = b.device_name ? `@${b.device_name}` : '';
      const behindTag = (b.unsynced_peer_events || 0) > 0 ? ` · ↻${b.unsynced_peer_events}` : '';
      const pillBtn = el('button', cls, `${label}${dtag} · #${shortId(b.native_id)}${behindTag}`);
      pillBtn.type = 'button';
      const copyPayload = b.app_kind === 'codex' ? `codex resume ${b.native_id}` : b.native_id;
      pillBtn.title =
        b.app_kind === 'codex'
          ? `Click to copy: codex resume ${b.native_id}`
          : `Click to copy ${label} ID: ${b.native_id}`;
      pillBtn.addEventListener('click', async () => {
        const ok = await writeTextToClipboard(copyPayload);
        showToast(ok ? `Copied "${copyPayload}"` : 'Clipboard copy failed');
      });
      detailPeersEl.appendChild(pillBtn);
    }

    const mirrorNowBtn = el('button', 'btn btn-ghost btn-xs', '⇄ Mirror');
    mirrorNowBtn.type = 'button';
    mirrorNowBtn.title = 'Mirror pending turns & chronologically align timestamps now';
    mirrorNowBtn.addEventListener('click', async () => {
      mirrorNowBtn.disabled = true;
      try {
        const res = await callBackend('bridge_mirror_now', { shared_id: sess.shared_id });
        const mirroredList = (res?.mirrored || []) as Array<Record<string, any>>;
        const lockedPeer = mirroredList.find((m) => m.locked);
        if (lockedPeer) {
          showToast('Codex tab currently holds writer lock — chronological splice will auto-apply once idle');
        } else if (res?.ok) {
          showToast('Mirrored turns & aligned native timestamps');
        } else {
          showToast(res?.error || 'Mirror check complete');
        }
        await refreshAll();
      } finally {
        mirrorNowBtn.disabled = false;
      }
    });
    detailPeersEl.appendChild(mirrorNowBtn);
  } else {
    const kind: AppKind = sess.app_kind || (selection?.mode === 'standalone' ? selection.appKind : 'codex');
    const nid: string = sess.native_id || (selection?.mode === 'standalone' ? selection.nativeId : '');
    const pillBtn = el(
      'button',
      `${harnessPillClass(kind)} pill-clickable`,
      `${harnessLabel(kind)} · #${shortId(nid)} (unbound)`,
    );
    pillBtn.type = 'button';
    const copyPayload = kind === 'codex' ? `codex resume ${nid}` : nid;
    pillBtn.title = `Click to copy: ${copyPayload}`;
    pillBtn.addEventListener('click', async () => {
      const ok = await writeTextToClipboard(copyPayload);
      showToast(ok ? `Copied "${copyPayload}"` : 'Clipboard copy failed');
    });
    detailPeersEl.appendChild(pillBtn);
    const promoteBtn = el('button', 'btn btn-sm', 'Promote to Shared');
    promoteBtn.type = 'button';
    promoteBtn.addEventListener('click', async () => {
      const bindArgs: Record<string, unknown> =
        kind === 'codex'
          ? { codex_thread_id: nid }
          : kind === 'antigravity'
            ? { agy_conversation_id: nid }
            : { app_kind: kind, native_id: nid };
      const res = await callBackend('bridge_bind_sessions', bindArgs);
      if (res?.ok && res.session?.shared_id) {
        showToast(`Created shared session #${shortId(res.session.shared_id)}`);
        await refreshAll();
        await selectSession({ mode: 'shared', sharedId: res.session.shared_id });
      }
    });
    detailPeersEl.appendChild(promoteBtn);
  }

  // Per-session quick Archive (reversible) & Delete (confirmed modal) actions
  const actionArgs: Record<string, unknown> = isShared
    ? { shared_id: sess.shared_id }
    : {
        app_kind: sess.app_kind || (selection?.mode === 'standalone' ? selection.appKind : 'codex'),
        native_id: sess.native_id || (selection?.mode === 'standalone' ? selection.nativeId : ''),
      };
  const archiveBtn = el('button', 'btn btn-ghost btn-xs', 'Archive');
  archiveBtn.type = 'button';
  archiveBtn.title = 'Reversibly archive this conversation from sidebars';
  archiveBtn.addEventListener('click', async () => {
    archiveBtn.disabled = true;
    try {
      const res = await callBackend('bridge_archive_session', { ...actionArgs, archived: true });
      if (res?.ok) {
        showToast(`Archived "${cleanDisplayTitle(lastTimelineTitle)}"`);
        selection = null;
        detailStageEl.classList.add('hidden');
        emptyStageEl.classList.remove('hidden');
        workspaceEl.classList.remove('has-selection');
        await refreshAll();
      } else {
        showToast(res?.error || 'Archive failed');
      }
    } finally {
      archiveBtn.disabled = false;
    }
  });
  const deleteBtn = el('button', 'btn btn-danger-ghost btn-xs', 'Delete');
  deleteBtn.type = 'button';
  deleteBtn.title = 'Permanently delete this conversation';
  deleteBtn.addEventListener('click', () => {
    pendingDeleteAction = { label: cleanDisplayTitle(lastTimelineTitle), args: actionArgs };
    $<HTMLParagraphElement>('delete-dialog-desc').textContent =
      `Permanently delete "${cleanDisplayTitle(lastTimelineTitle)}"${isShared ? ' from both Codex and Antigravity' : ''}? Use Archive instead if you want to keep its history.`;
    deleteDialog.showModal();
  });
  detailPeersEl.append(archiveBtn, deleteBtn);

  // Lock Telemetry Bar
  lockActionsEl.replaceChildren();
  const lock: LockInfo | undefined = isShared ? sess.lock : undefined;
  if (isShared && lock?.locked && lock.lease) {
    lockBarEl.className = 'lock-bar lock-active';
    const who = harnessLabel(lock.lease.holder_app);
    const devPart = lock.lease.holder_device_name ? ` on ${lock.lease.holder_device_name}` : '';
    const age = Math.max(0, Math.floor((lock.age_ms || 0) / 1000));
    lockTextEl.textContent = `🔒 Exclusive write lock held by ${who}${devPart} (#${shortId(lock.lease.holder_native_id)}) · ${age}s`;

    const releaseBtn = el('button', 'btn btn-sm btn-danger', 'Force Release');
    releaseBtn.type = 'button';
    releaseBtn.addEventListener('click', () => {
      pendingLockAction = { sharedId: sess.shared_id, mode: 'release' };
      lockDialog.showModal();
    });
    lockActionsEl.appendChild(releaseBtn);
  } else if (isShared) {
    const bindings: Binding[] = sess.bindings || [];
    const codexRunningBinding = bindings.find((b) => b.app_kind === 'codex' && b.turn_running);
    const codexTabOpenBinding = bindings.find((b) => b.app_kind === 'codex' && b.writer_locked && !b.turn_running);
    const qCount = (data.queue || []).length;
    if (codexRunningBinding) {
      lockBarEl.className = 'lock-bar lock-active';
      lockTextEl.textContent = `🔒 Codex turn running (#${shortId(codexRunningBinding.native_id)}) — wait for completion or queue below`;
    } else if (codexTabOpenBinding) {
      const pendingEvs = Number(codexTabOpenBinding.unsynced_peer_events || 0);
      if (pendingEvs > 0) {
        lockBarEl.className = 'lock-bar lock-active';
        lockTextEl.textContent = `Codex tab open (#${shortId(codexTabOpenBinding.native_id)}) · switch tab in Codex to render ${pendingEvs} new event(s), or send directly (hook auto-syncs context)`;
      } else {
        lockBarEl.className = 'lock-bar lock-idle';
        lockTextEl.textContent = `Write lock: Idle (Codex tab #${shortId(codexTabOpenBinding.native_id)} open & in sync) — safe to send from either app`;
      }
    } else {
      lockBarEl.className = 'lock-bar lock-idle';
      lockTextEl.textContent =
        qCount > 0
          ? `Write lock: Idle · ${qCount} queued message(s) ready to dispatch`
          : 'Write lock: Idle — safe to send from Codex or Antigravity';
    }
  } else {
    lockBarEl.className = 'lock-bar lock-idle';
    lockTextEl.textContent = sess.native_active
      ? 'Native session currently active — promote to shared to enforce cross-app locking'
      : 'Standalone session — switch & sync below to bind automatically';
  }

  currentContinuity = (data.continuity || null) as ContinuityBrief | null;
  renderQueueStrip(isShared ? String(sess.shared_id || '') : '', (data.queue || []) as QueueItem[]);
  renderContinuityStrip(currentContinuity);
  renderTimelineCards(forceScrollBottom);
  renderDockExtras();
}

function renderContinuityStrip(cont: ContinuityBrief | null): void {
  continuityStripEl.replaceChildren();
  const dirtyCount = Number(cont?.git_state?.dirty_count || 0);
  if (cont?.resume_prompt) {
    btnResumeTask.title = `Resume: ${cont.resume_prompt}`;
  } else {
    btnResumeTask.title = 'Auto-synthesize Task Continuity resume prompt & continue unfinished task';
  }
  if (!cont || !cont.has_context || (!cont.needs_continuation && dirtyCount === 0)) {
    continuityStripEl.classList.add('hidden');
    return;
  }

  continuityStripEl.classList.remove('hidden');
  const isUrgent = cont.turn_outcome === 'interrupted_mid_turn' || cont.turn_outcome === 'unanswered_user_prompt';
  continuityStripEl.className = `continuity-strip${isUrgent ? ' is-urgent' : ''}`;

  const head = el('div', 'continuity-head');
  const statusWrap = el('div', 'continuity-status');
  const fromLbl = cont.last_harness_label || harnessShortTag(cont.last_harness || 'codex');
  let headline = '';
  if (cont.turn_outcome === 'interrupted_mid_turn') {
    const steps = Number(cont.trailing_tool_steps || 0);
    headline = `⚡ Interrupted mid-turn in ${fromLbl}${steps > 0 ? ` (${steps} tool step${steps === 1 ? '' : 's'} executed)` : ''}`;
  } else if (cont.turn_outcome === 'unanswered_user_prompt') {
    headline = `⚡ Pending unanswered request in ${fromLbl}`;
  } else if (cont.turn_outcome === 'has_pending_subtasks') {
    const pCount = (cont.pending_tasks || []).length;
    headline = `↻ ${pCount} remaining checklist step${pCount === 1 ? '' : 's'} from ${fromLbl}`;
  } else {
    const branch = cont.git_state?.git_branch ? ` on ${cont.git_state.git_branch}` : '';
    headline = `✓ Active working tree${branch} (${dirtyCount} uncommitted file${dirtyCount === 1 ? '' : 's'})`;
  }
  statusWrap.appendChild(el('span', 'continuity-title', headline));
  if (dirtyCount > 0 && cont.turn_outcome !== 'completed') {
    statusWrap.appendChild(el('span', 'pill pill-muted', `${dirtyCount} dirty git file${dirtyCount === 1 ? '' : 's'}`));
  }
  head.appendChild(statusWrap);

  const actions = el('div', 'continuity-actions');
  const resumeBtn = el('button', 'btn btn-primary btn-xs', `⚡ Resume in ${harnessShortTag(targetApp)}`);
  resumeBtn.type = 'button';
  resumeBtn.dataset.role = 'continuity-resume-btn';
  resumeBtn.title = cont.resume_prompt || 'Switch & auto-resume task';
  resumeBtn.addEventListener('click', () => {
    runHandoff(false, true).catch(() => {});
  });
  actions.appendChild(resumeBtn);

  if (cont.resume_prompt) {
    const editBtn = el('button', 'btn btn-ghost btn-xs', 'Edit Prompt');
    editBtn.type = 'button';
    editBtn.title = 'Pre-fill composer with suggested continuation prompt';
    editBtn.addEventListener('click', () => {
      promptInput.value = cont.resume_prompt;
      promptInput.focus();
    });
    actions.appendChild(editBtn);
  }
  head.appendChild(actions);
  continuityStripEl.appendChild(head);

  // Compact on-demand disclosure (per Modern Web Guidance content-first-noise-reduction)
  const pendingItems = cont.pending_tasks || [];
  const dirtyFiles = cont.git_state?.dirty_files || [];
  if (cont.active_user_goal || pendingItems.length > 0 || dirtyFiles.length > 0) {
    const det = el('details', 'continuity-details');
    const parts: string[] = [];
    if (cont.active_user_goal) parts.push(`Goal: ${cont.active_user_goal.slice(0, 72)}${cont.active_user_goal.length > 72 ? '…' : ''}`);
    else if (pendingItems.length > 0) parts.push(`Next: ${pendingItems[0].slice(0, 72)}`);
    det.appendChild(el('summary', '', parts.join(' · ') || 'Inspect Task Continuity Capsule'));
    const body = el('div', 'continuity-details-body');
    if (cont.active_user_goal) {
      const gRow = el('p', 'continuity-goal');
      gRow.append(el('strong', '', 'Active goal: '), document.createTextNode(cont.active_user_goal));
      body.appendChild(gRow);
    }
    if (pendingItems.length > 0) {
      const ul = el('ul', 'continuity-checklist');
      for (const item of pendingItems.slice(0, 5)) {
        ul.appendChild(el('li', '', `☐ ${item}`));
      }
      body.appendChild(ul);
    }
    if (dirtyFiles.length > 0) {
      const chips = el('div', 'file-chips');
      for (const df of dirtyFiles.slice(0, 8)) {
        const chip = el('span', 'file-chip', df);
        chip.title = df;
        chips.appendChild(chip);
      }
      body.appendChild(chips);
    }
    det.appendChild(body);
    continuityStripEl.appendChild(det);
  }
}

interface TimelineDisplayUnit {
  primary: BridgeEvent;
  precedingTools: BridgeEvent[];
  mergedFiles: string[];
}

function coalesceTimelineUnits(events: BridgeEvent[]): TimelineDisplayUnit[] {
  const units: TimelineDisplayUnit[] = [];
  let pendingTools: BridgeEvent[] = [];

  const flushOrphanTools = () => {
    for (const te of pendingTools) {
      units.push({
        primary: te,
        precedingTools: [],
        mergedFiles: Array.from(new Set(te.changed_files || [])),
      });
    }
    pendingTools = [];
  };

  for (const ev of events) {
    if (ev.role === 'tool_summary') {
      if (
        pendingTools.length > 0 &&
        (pendingTools[0].origin_app !== ev.origin_app || pendingTools[0].origin_native_id !== ev.origin_native_id)
      ) {
        flushOrphanTools();
      }
      pendingTools.push(ev);
      continue;
    }

    if (
      ev.role === 'assistant' &&
      pendingTools.length > 0 &&
      pendingTools[0].origin_app === ev.origin_app &&
      pendingTools[0].origin_native_id === ev.origin_native_id
    ) {
      const files = new Set<string>();
      for (const te of pendingTools) {
        for (const f of te.changed_files || []) if (f) files.add(f);
      }
      for (const f of ev.changed_files || []) if (f) files.add(f);
      units.push({
        primary: ev,
        precedingTools: pendingTools,
        mergedFiles: Array.from(files),
      });
      pendingTools = [];
      continue;
    }

    flushOrphanTools();
    units.push({
      primary: ev,
      precedingTools: [],
      mergedFiles: Array.from(new Set(ev.changed_files || [])),
    });
  }
  flushOrphanTools();
  return units;
}

function renderTimelineCards(forceScrollBottom = false): void {
  const allEvents = mergeUniqueEvents(prependedOlderEvents, lastTimelineEvents);
  const tf = timelineFilterTerm.trim().toLowerCase();
  const visibleEvents = allEvents.filter((ev) => {
    if (chatOnlyMode && ev.role === 'tool_summary') return false;
    if (!tf) return true;
    return (
      (ev.content_md || '').toLowerCase().includes(tf) ||
      (ev.model || '').toLowerCase().includes(tf) ||
      ev.origin_app.toLowerCase().includes(tf) ||
      `#${shortId(ev.origin_native_id)}`.toLowerCase().includes(tf)
    );
  });

  // Timeline events (fingerprinted so background 6s polls never reset scrollTop or collapse <details>)
  const firstEv = visibleEvents[0];
  const lastEv = visibleEvents[visibleEvents.length - 1];
  const nextFp = `${selectionKey(selection)}::${visibleEvents.length}::${firstEv?.seq ?? 0}::${lastEv?.seq ?? 0}::${lastEv?.content_md?.length ?? 0}::${hasOlderTimelineEvents ? 1 : 0}::${chatOnlyMode ? 1 : 0}::${tf}`;
  if (!forceScrollBottom && nextFp === lastTimelineFingerprint) {
    return;
  }

  const prevScrollTop = timelineEl.scrollTop;
  const wasNearBottom =
    forceScrollBottom ||
    timelineEl.scrollHeight <= timelineEl.clientHeight ||
    timelineEl.scrollHeight - timelineEl.scrollTop - timelineEl.clientHeight < 72;
  const openDisclosureKeys = new Set<string>();
  for (const det of timelineEl.querySelectorAll<HTMLDetailsElement>('details[data-disclosure-key]')) {
    if (det.open && det.dataset.disclosureKey) {
      openDisclosureKeys.add(det.dataset.disclosureKey);
    }
  }
  lastTimelineFingerprint = nextFp;

  timelineEl.replaceChildren();
  if (hasOlderTimelineEvents && selection?.mode === 'shared' && oldestLoadedSeq > 1) {
    const olderWrap = el('div', 'load-older-wrap');
    const olderBtn = el('button', 'btn btn-subtle btn-sm', `↑ Load earlier turns (before seq #${oldestLoadedSeq})`);
    olderBtn.type = 'button';
    olderBtn.addEventListener('click', () => {
      olderBtn.disabled = true;
      olderBtn.textContent = 'Loading earlier turns…';
      loadOlderTurns().catch(() => {
        olderBtn.disabled = false;
        olderBtn.textContent = `↑ Load earlier turns (before seq #${oldestLoadedSeq})`;
      });
    });
    olderWrap.appendChild(olderBtn);
    timelineEl.appendChild(olderWrap);
  }

  if (visibleEvents.length === 0) {
    timelineEl.appendChild(
      el(
        'p',
        'card-meta',
        allEvents.length > 0
          ? 'No messages in this conversation match the active filter.'
          : 'No recorded turns yet in this session.',
      ),
    );
  } else {
    const units = coalesceTimelineUnits(visibleEvents);
    for (const unit of units) {
      const ev = unit.primary;
      const originCls =
        ev.origin_app === 'codex' || ev.origin_app === 'antigravity'
          ? `origin-${ev.origin_app}`
          : 'origin-custom';
      const card = el('article', `event-card ${originCls} role-${ev.role}`);
      const customAccent = harnessSpecs[ev.origin_app]?.accent_color;
      if (originCls === 'origin-custom' && customAccent) {
        card.style.setProperty('--harness-accent', customAccent);
      }
      const head = el('div', 'event-head');
      const originWrap = el('div', 'event-origin');
      originWrap.appendChild(createAppSvgIcon(ev.origin_app, true));
      originWrap.appendChild(el('span', harnessPillClass(ev.origin_app), harnessLabel(ev.origin_app)));
      const gitTag = ev.git_branch || ev.git_sha ? `git:${ev.git_branch || ''}${ev.git_sha ? '@' + ev.git_sha : ''}` : '';
      const roleTag = ev.role === 'tool_summary' ? 'INTERRUPTED / TOOLS' : ev.role.toUpperCase();
      const provenance = [
        ev.origin_device_name ? `@${ev.origin_device_name}` : '',
        ev.origin_client && ev.origin_client !== ev.origin_app ? ev.origin_client : '',
        `#${shortId(ev.origin_native_id)}`,
        ev.model || '',
        gitTag,
        roleTag,
      ]
        .filter(Boolean)
        .join(' · ');
      originWrap.appendChild(el('span', 'mono', provenance));
      head.appendChild(originWrap);

      const rightWrap = el('div', 'event-head-right');
      const tsStr = ev.created_at_ms
        ? new Date(ev.created_at_ms).toLocaleString([], {
            month: '2-digit',
            day: '2-digit',
            hour: '2-digit',
            minute: '2-digit',
          })
        : '';
      rightWrap.appendChild(el('span', 'mono', `seq #${ev.seq}${tsStr ? ' · ' + tsStr : ''}`));
      if (ev.role !== 'tool_summary' && ev.content_md) {
        rightWrap.appendChild(
          createCopyButton(() => ev.content_md, `Copy ${ev.role} message seq #${ev.seq}`),
        );
      }
      head.appendChild(rightWrap);
      card.appendChild(head);

      // Coalesced tool steps folded neatly inside the assistant turn card for effortless human reading
      if (!chatOnlyMode && unit.precedingTools.length > 0) {
        const combinedTools = unit.precedingTools
          .map((t) => (t.content_md || '').trim())
          .filter(Boolean)
          .join('\n');
        if (combinedTools) {
          const det = el('details', 'tool-details turn-tools-grouped');
          const tKey = `turn-tools-${ev.seq}`;
          det.dataset.disclosureKey = tKey;
          if (openDisclosureKeys.has(tKey)) det.open = true;
          const stepLines = combinedTools.split('\n').filter((ln) => ln.trim()).length;
          const touchedCount = unit.mergedFiles.length;
          det.appendChild(
            el(
              'summary',
              '',
              `Executed ${stepLines} tool step${stepLines === 1 ? '' : 's'}${touchedCount > 0 ? ` · ${touchedCount} file(s) touched` : ''}`,
            ),
          );
          det.appendChild(el('pre', '', combinedTools));
          card.appendChild(det);
        }
      }

      if (ev.role === 'tool_summary') {
        const det = el('details', 'tool-details');
        const tKey = `tool-${ev.seq}`;
        det.dataset.disclosureKey = tKey;
        if (openDisclosureKeys.has(tKey) || ev === visibleEvents[visibleEvents.length - 1]) det.open = true;
        const lineCount = ev.content_md ? ev.content_md.split('\n').filter(Boolean).length : 0;
        const fileCount = unit.mergedFiles.length;
        det.appendChild(
          el(
            'summary',
            '',
            `⚡ Unfinished / standalone tool steps (${lineCount} step${lineCount === 1 ? '' : 's'}${fileCount > 0 ? ` · ${fileCount} file(s) touched` : ''})`,
          ),
        );
        det.appendChild(el('pre', '', ev.content_md));
        card.appendChild(det);
      } else {
        const rawBody = chatOnlyMode
          ? (ev.content_md || '').replace(/<details>[\s\S]*?<\/details>/gi, '').trim()
          : ev.content_md || '';
        card.appendChild(renderSafeEventBody(rawBody, ev.seq, openDisclosureKeys));
      }

      if (!chatOnlyMode && unit.mergedFiles.length > 0) {
        const chips = el('div', 'file-chips');
        for (const f of unit.mergedFiles.slice(0, 10)) {
          const chip = el('span', 'file-chip', baseName(f));
          chip.title = f;
          chips.appendChild(chip);
        }
        card.appendChild(chips);
      }
      timelineEl.appendChild(card);
    }
    timelineEl.scrollTop = wasNearBottom ? timelineEl.scrollHeight : prevScrollTop;
  }
}

function renderDockExtras(): void {
  dockExtras.replaceChildren();

  // Quick 1-click terminal resume helper whenever a Codex thread binding exists
  const bindings = (currentDetailSession?.bindings || []) as Binding[];
  const cxBinding = bindings.find((b) => b.app_kind === 'codex' && b.is_local_device !== false);
  const cxTid =
    cxBinding?.native_id ||
    (selection?.mode === 'standalone' && selection.appKind === 'codex' ? selection.nativeId : '');
  const wsPath = String(currentDetailSession?.workspace_path || '').trim();
  if (cxTid) {
    const cmdStr = wsPath ? `cd "${wsPath}" && codex resume ${cxTid}` : `codex resume ${cxTid}`;
    const copyCmdBtn = el('button', 'btn btn-ghost btn-sm', 'Terminal Cmd');
    copyCmdBtn.type = 'button';
    copyCmdBtn.title = `Copy: ${cmdStr}`;
    copyCmdBtn.addEventListener('click', async () => {
      const ok = await writeTextToClipboard(cmdStr);
      showToast(ok ? `Copied "${cmdStr}"` : 'Clipboard copy failed');
    });
    dockExtras.appendChild(copyCmdBtn);
  }

  if (!mcpApp) return;

  if (hostCaps.updateModelContext) {
    const attachBtn = el('button', 'btn btn-ghost btn-sm', '📎 Attach Context Pill');
    attachBtn.type = 'button';
    attachBtn.addEventListener('click', async () => {
      if (!mcpApp) return;
      const tail = lastTimelineEvents
        .slice(-6)
        .map((e) => `[${e.origin_app} #${shortId(e.origin_native_id)} ${e.role}] ${e.content_md.slice(0, 500)}`)
        .join('\n\n');
      await mcpApp.updateModelContext({
        content: [
          {
            type: 'text',
            text: `Synced context from "${lastTimelineTitle}":\n\n${tail}`,
            _meta: {
              'com.google.antigravity/ui': {
                label: `⇄ ${lastTimelineTitle.slice(0, 28)}`,
                description: `${lastTimelineEvents.length} events from Session Bridge`,
              },
            },
          } as any,
        ],
      });
      showToast('Attached session context pill to your next Antigravity message');
    });
    dockExtras.appendChild(attachBtn);
  }
}

function setTargetApp(app: AppKind): void {
  targetApp = app;
  for (const btn of document.querySelectorAll<HTMLButtonElement>('.target-btn')) {
    btn.classList.toggle('active', btn.dataset.target === app);
  }
  const contBtn = continuityStripEl.querySelector<HTMLButtonElement>('button[data-role="continuity-resume-btn"]');
  if (contBtn) {
    contBtn.textContent = `⚡ Resume in ${harnessShortTag(app)}`;
  }
}

// ------------------------------------------------------------------
// Actions: Refresh, Pair, Handoff, Queue, Lock Override
// ------------------------------------------------------------------

async function refreshAll(): Promise<void> {
  const [res, projRes, autoRes] = await Promise.all([
    callBackend('bridge_list_sessions', { limit: 60 }),
    callBackend('bridge_list_projects', { limit: 50 }).catch(() => null),
    callBackend('bridge_auto_sync', {}).catch(() => null),
  ]);
  if (projRes && Array.isArray(projRes.projects)) {
    projectsCache = projRes.projects;
    renderWorkspaceFilter();
  }
  if (autoRes && typeof autoRes.enabled === 'boolean') {
    autoSyncState = autoRes;
  } else if (res?.auto_sync) {
    autoSyncState = res.auto_sync;
  }
  if (res && Array.isArray(res.shared_sessions)) {
    stateData = res;
    syncHarnessSpecs(res.harnesses);
    renderList();
    if (res.focus_shared_id && !selection) {
      await selectSession({ mode: 'shared', sharedId: res.focus_shared_id });
    } else if (selection) {
      const args =
        selection.mode === 'shared'
          ? { shared_id: selection.sharedId, limit: 100 }
          : { app_kind: selection.appKind, native_id: selection.nativeId, limit: 100 };
      const tl = await callBackend('bridge_read_timeline', args);
      if (tl?.ok) renderDetail(tl);
    }
  }
}

async function setAutoSync(enabled: boolean, runNow = false): Promise<void> {
  autoSyncToggle.disabled = true;
  autoSyncState = { ...autoSyncState, enabled, running: enabled || runNow };
  renderAutoSyncUI();
  try {
    const res = await callBackend('bridge_auto_sync', { enabled, run_now: enabled || runNow });
    if (res && typeof res.enabled === 'boolean') {
      autoSyncState = res;
      renderAutoSyncUI();
      showToast(
        enabled
          ? 'Auto-Sync ON — projects & chats will sync automatically'
          : 'Auto-Sync paused (manual sync & hooks still active)',
      );
      window.setTimeout(() => {
        refreshAll().catch(() => {});
      }, 1600);
    }
  } finally {
    autoSyncToggle.disabled = false;
  }
}

function syncFilterControlsUI(): void {
  for (const btn of document.querySelectorAll<HTMLButtonElement>('.time-pill')) {
    const d = Number(btn.dataset.days || '0');
    const active = d === timeFilterDays;
    btn.classList.toggle('active', active);
    btn.setAttribute('aria-pressed', String(active));
  }
  hideTinyBtn.classList.toggle('active', hideTinyProjects);
  hideTinyBtn.setAttribute('aria-pressed', String(hideTinyProjects));
}

async function runTidyPreview(): Promise<void> {
  const box = $<HTMLDivElement>('tidy-preview-box');
  box.textContent = 'Scanning Codex & Antigravity sessions…';
  const codexDays = Math.max(0, Number($<HTMLInputElement>('tidy-codex-days').value || '30'));
  const agyDays = Math.max(0, Number($<HTMLInputElement>('tidy-agy-days').value || '14'));
  const removeDups = $<HTMLInputElement>('tidy-remove-dups').checked;
  const res = await callBackend('bridge_cleanup_sessions', {
    codex_archive_days: codexDays,
    agy_archive_days: agyDays,
    remove_duplicates: removeDups,
    dry_run: true,
  });
  if (!res?.ok) {
    box.textContent = res?.error || 'Preview failed.';
    return;
  }
  const sm = res.summary || {};
  box.replaceChildren();
  const grid = el('div', 'tidy-stat-grid');
  const addStat = (label: string, val: number) => {
    const row = el('div', 'tidy-stat');
    row.append(el('span', '', label), el('strong', '', String(val)));
    grid.appendChild(row);
  };
  addStat(`Archive Codex (>${codexDays}d)`, Number(sm.codex_to_archive || 0));
  addStat(`Archive AGY (>${agyDays}d)`, Number(sm.agy_to_archive || 0));
  addStat('Delete Codex dups', Number(sm.codex_duplicates_to_delete || 0));
  addStat('Delete AGY dups', Number(sm.agy_duplicates_to_delete || 0));
  box.appendChild(grid);

  const dups = [...(res.codex_duplicate_preview || []), ...(res.agy_duplicate_preview || [])];
  if (dups.length > 0) {
    box.appendChild(el('span', '', 'Duplicate copies to remove:'));
    const ul = el('ul', 'tidy-sample-list');
    for (const d of dups.slice(0, 6)) {
      ul.appendChild(el('li', '', cleanDisplayTitle(d.title || d.native_id)));
    }
    box.appendChild(ul);
  }
}

function openTidyModal(): void {
  tidyDialog.showModal();
  runTidyPreview().catch(() => {});
}

function openProjectSyncModal(): void {
  const wsSel = $<HTMLSelectElement>('project-sync-ws');
  wsSel.replaceChildren();
  if (projectsCache.length === 0) {
    wsSel.appendChild(new Option('No projects detected yet', ''));
  } else {
    for (const p of projectsCache) {
      const nameStr = p.names_differ ? `Codex: ${p.codex_name} / AGY: ${p.agy_name}` : (p.display_name || p.name);
      const lbl = `${nameStr} — CX ${p.codex_count}(+${p.codex_unbound}) · AG ${p.antigravity_count}(+${p.antigravity_unbound})`;
      wsSel.appendChild(new Option(lbl, p.project_key));
    }
    if (selectedProjectKey) wsSel.value = selectedProjectKey;
  }
  projectSyncDialog.showModal();
}

function openPairModal(): void {
  const cxSel = $<HTMLSelectElement>('pair-codex-select');
  const agSel = $<HTMLSelectElement>('pair-agy-select');
  const extraBox = $<HTMLDivElement>('pair-extra-harnesses');
  cxSel.replaceChildren(new Option('— None (bind later) —', ''));
  for (const t of stateData.codex_threads) {
    cxSel.appendChild(new Option(`[#${shortId(t.native_id)}] ${t.title}`, t.native_id));
  }
  agSel.replaceChildren(new Option('— None (bind later) —', ''));
  for (const c of stateData.antigravity_conversations) {
    agSel.appendChild(new Option(`[#${shortId(c.native_id)}] ${c.title}`, c.native_id));
  }
  extraBox.replaceChildren();
  const extraMap = stateData.extra_sessions || {};
  for (const [kind, items] of Object.entries(extraMap)) {
    if (!Array.isArray(items) || items.length === 0) continue;
    const lbl = el('label', 'field');
    lbl.appendChild(el('span', '', `${harnessLabel(kind)} Session`));
    const sel = el('select', 'pair-extra-select');
    sel.dataset.harnessKind = kind;
    sel.appendChild(new Option('— None (bind later) —', ''));
    for (const item of items) {
      sel.appendChild(new Option(`[#${shortId(item.native_id)}] ${item.title}`, item.native_id));
    }
    lbl.appendChild(sel);
    extraBox.appendChild(lbl);
  }
  $<HTMLInputElement>('pair-title').value = '';
  pairDialog.showModal();
}

async function runHandoff(queueOnly = false, autoResume = false): Promise<void> {
  if (!selection) return;
  const prompt = promptInput.value.trim();

  if (queueOnly) {
    const qMsg = prompt || (autoResume ? currentContinuity?.resume_prompt || '' : '');
    if (selection.mode !== 'shared' || !qMsg) {
      dockFeedback.textContent = 'Queue requires a bound shared session and non-empty message.';
      return;
    }
    const res = await callBackend('bridge_queue_message', {
      shared_id: selection.sharedId,
      target_app: targetApp,
      message_text: qMsg,
    });
    if (res?.ok) {
      promptInput.value = '';
      dockFeedback.textContent = `Queued message #${res.queue_item?.id} for ${harnessLabel(targetApp)}.`;
      showToast('Message added to bridge queue');
      await refreshAll();
    } else {
      dockFeedback.textContent = res?.error || 'Queue failed.';
    }
    return;
  }

  dockFeedback.textContent = autoResume
    ? `Resuming task in ${harnessLabel(targetApp)} with Task Continuity Capsule…`
    : `Switching to ${harnessLabel(targetApp)}…`;
  const args: Record<string, unknown> = {
    target_app: targetApp,
    prompt,
    auto_resume: autoResume,
  };
  if (selection.mode === 'shared') {
    args.shared_id = selection.sharedId;
  } else {
    args.source_app = selection.appKind;
    args.source_native_id = selection.nativeId;
  }

  const res = await callBackend('bridge_handoff', args);
  if (!res?.ok) {
    dockFeedback.textContent = res?.error || 'Handoff failed.';
    return;
  }

  // If running inside Antigravity aux_pane and Sidecar couldn't create conversation directly,
  // use MCP App's native `app.sendMessage({ _meta: { "com.google.antigravity/message": { target: "new" } } })`!
  if (res.status === 'needs_client_launch' && mcpApp && hostCaps.message && res.ready_prompt) {
    try {
      const sent = await mcpApp.sendMessage({
        role: 'user',
        content: [{ type: 'text', text: String(res.ready_prompt) }],
        _meta: { 'com.google.antigravity/message': { target: 'new' } },
      } as any);
      const newConvId = (sent as any)?._meta?.['com.google.antigravity/message']?.conversationId;
      if (newConvId && res.shared_id) {
        await callBackend('bridge_bind_sessions', {
          shared_id: res.shared_id,
          agy_conversation_id: newConvId,
        });
        dockFeedback.textContent = `Spawned & bound Antigravity conversation #${shortId(newConvId)}!`;
        promptInput.value = '';
        await refreshAll();
        return;
      }
    } catch {
      // Fall through to showing hint
    }
  }

  promptInput.value = '';
  dockFeedback.textContent = res.hint || res.message || `Status: ${res.status}`;
  showToast(res.status === 'queued' ? 'Peer locked — queued message safely' : `Synced to ${targetApp}`);
  await refreshAll();
  if (res.shared_id) {
    await selectSession({ mode: 'shared', sharedId: res.shared_id });
  }
}

// ------------------------------------------------------------------
// Event Wiring & Light-Dismiss Fallback (per Modern Web Guidance)
// ------------------------------------------------------------------

function setupEventListeners(): void {
  $('btn-refresh').addEventListener('click', () => refreshAll());
  btnSyncNow.addEventListener('click', async () => {
    btnSyncNow.disabled = true;
    try {
      const res = await callBackend('bridge_sync_now', {});
      showToast(res?.ok ? 'Cross-device sync complete' : (res?.hub?.error || 'Sync failed'));
      await refreshAll();
    } finally {
      btnSyncNow.disabled = false;
    }
  });
  autoSyncToggle.addEventListener('change', () => {
    setAutoSync(autoSyncToggle.checked, autoSyncToggle.checked).catch(() => {});
  });
  agyPushModeSelect.addEventListener('change', async () => {
    const mode = agyPushModeSelect.value as 'initial_only' | 'always' | 'off';
    agyPushModeSelect.disabled = true;
    try {
      const res = await callBackend('bridge_auto_sync', { agy_live_push_mode: mode });
      if (res?.ok) {
        autoSyncState = { ...autoSyncState, ...res };
        renderAutoSyncUI();
        const msg =
          mode === 'initial_only'
            ? 'AGY updates set to Silent (0 blue dots; injects automatically on next message)'
            : mode === 'always'
              ? 'AGY updates set to Live Push (renders every completed Codex turn immediately)'
              : 'AGY background push turned Off (0 blue dots)';
        showToast(msg);
      }
    } finally {
      agyPushModeSelect.disabled = false;
    }
  });
  $('btn-autosync-run').addEventListener('click', async () => {
    showToast('Running full project & session sync sweep…');
    await setAutoSync(autoSyncState.enabled, true);
  });
  $('btn-empty-autosync').addEventListener('click', async () => {
    await setAutoSync(true, true);
  });
  promptInput.addEventListener('keydown', (e) => {
    if ((e.metaKey || e.ctrlKey) && e.key === 'Enter') {
      e.preventDefault();
      runHandoff(false);
    }
  });
  $('btn-tidy-open').addEventListener('click', openTidyModal);
  $('btn-tidy-preview').addEventListener('click', () => {
    runTidyPreview().catch(() => {});
  });
  $('btn-project-sync-open').addEventListener('click', openProjectSyncModal);
  $('btn-pair-open').addEventListener('click', openPairModal);
  $('btn-empty-pair').addEventListener('click', openPairModal);
  $('btn-back-mobile').addEventListener('click', () => {
    workspaceEl.classList.remove('has-selection');
  });

  syncFilterControlsUI();
  for (const btn of document.querySelectorAll<HTMLButtonElement>('.time-pill')) {
    btn.addEventListener('click', () => {
      const d = Number(btn.dataset.days || '0');
      timeFilterDays = d === 7 || d === 30 ? d : 0;
      try {
        window.localStorage.setItem('bridge_time_days', String(timeFilterDays));
      } catch {
        // ignore storage restrictions in sandboxed iframes
      }
      syncFilterControlsUI();
      renderList();
    });
  }
  hideTinyBtn.addEventListener('click', () => {
    hideTinyProjects = !hideTinyProjects;
    try {
      window.localStorage.setItem('bridge_hide_tiny', hideTinyProjects ? '1' : '0');
    } catch {
      // ignore
    }
    syncFilterControlsUI();
    renderList();
  });

  timelineFilterInputEl.addEventListener('input', () => {
    timelineFilterTerm = timelineFilterInputEl.value;
    renderTimelineCards(false);
  });

  chatOnlyBtn.addEventListener('click', () => {
    chatOnlyMode = !chatOnlyMode;
    chatOnlyBtn.classList.toggle('active', chatOnlyMode);
    chatOnlyBtn.setAttribute('aria-pressed', String(chatOnlyMode));
    renderTimelineCards(false);
  });

  exportMdBtn.addEventListener('click', async () => {
    const allEvents = mergeUniqueEvents(prependedOlderEvents, lastTimelineEvents);
    const filtered = chatOnlyMode ? allEvents.filter((e) => e.role !== 'tool_summary') : allEvents;
    if (filtered.length === 0) {
      showToast('No conversation turns to export');
      return;
    }
    const mdLines: string[] = [`# ${lastTimelineTitle}`, ''];
    for (const ev of filtered) {
      const appLbl = harnessLabel(ev.origin_app);
      const ts = ev.created_at_ms ? new Date(ev.created_at_ms).toISOString().replace('T', ' ').slice(0, 16) : '';
      mdLines.push(`### [${appLbl} · #${shortId(ev.origin_native_id)} · ${ev.role.toUpperCase()}${ts ? ' · ' + ts : ''}] (seq #${ev.seq})`);
      mdLines.push(ev.content_md || '');
      mdLines.push('');
    }
    const ok = await writeTextToClipboard(mdLines.join('\n'));
    showToast(ok ? `Copied ${filtered.length} turn(s) as Markdown` : 'Clipboard copy failed');
  });

  $('search-input').addEventListener('input', (e) => {
    searchTerm = (e.target as HTMLInputElement).value;
    renderList();
  });

  document.addEventListener('keydown', (e) => {
    const active = document.activeElement as HTMLElement | null;
    const inEditable =
      active instanceof HTMLInputElement ||
      active instanceof HTMLTextAreaElement ||
      active instanceof HTMLSelectElement ||
      Boolean(active?.isContentEditable);
    if (((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') || (!inEditable && e.key === '/' && !e.metaKey && !e.ctrlKey && !e.altKey)) {
      if (document.querySelector('dialog[open]')) return;
      e.preventDefault();
      const sInput = $<HTMLInputElement>('search-input');
      sInput.focus();
      sInput.select();
    }
  });

  workspaceFilterEl.addEventListener('change', () => {
    selectedProjectKey = workspaceFilterEl.value;
    renderList();
  });

  for (const tabBtn of document.querySelectorAll<HTMLButtonElement>('.tab')) {
    tabBtn.addEventListener('click', () => {
      activeTab = tabBtn.dataset.tab as 'shared' | 'projects' | 'codex' | 'antigravity';
      for (const b of document.querySelectorAll<HTMLButtonElement>('.tab')) {
        const isAct = b === tabBtn;
        b.classList.toggle('active', isAct);
        b.setAttribute('aria-selected', String(isAct));
      }
      renderList();
    });
  }

  for (const tbtn of document.querySelectorAll<HTMLButtonElement>('.target-btn')) {
    tbtn.addEventListener('click', () => setTargetApp(tbtn.dataset.target as AppKind));
  }

  $('btn-handoff').addEventListener('click', () => runHandoff(false, false));
  btnResumeTask.addEventListener('click', () => runHandoff(false, true));
  $('btn-queue').addEventListener('click', () => runHandoff(true, false));

  pairDialog.addEventListener('close', async () => {
    const val = pairDialog.returnValue;
    pairDialog.returnValue = '';
    if (val !== 'confirm') return;
    const codexId = $<HTMLSelectElement>('pair-codex-select').value || undefined;
    const agyId = $<HTMLSelectElement>('pair-agy-select').value || undefined;
    const extraBindings: Record<string, string> = {};
    for (const sel of pairDialog.querySelectorAll<HTMLSelectElement>('select.pair-extra-select')) {
      const k = sel.dataset.harnessKind;
      if (k && sel.value) extraBindings[k] = sel.value;
    }
    const title = $<HTMLInputElement>('pair-title').value.trim();
    if (!codexId && !agyId && Object.keys(extraBindings).length === 0) {
      showToast('Pick at least one session to pair');
      return;
    }
    const res = await callBackend('bridge_bind_sessions', {
      codex_thread_id: codexId,
      agy_conversation_id: agyId,
      extra_bindings: Object.keys(extraBindings).length > 0 ? extraBindings : undefined,
      title,
    });
    if (res?.ok && res.session?.shared_id) {
      showToast(`Paired shared session #${shortId(res.session.shared_id)}`);
      activeTab = 'shared';
      await refreshAll();
      await selectSession({ mode: 'shared', sharedId: res.session.shared_id });
    } else {
      showToast(res?.error || 'Failed to pair sessions');
    }
  });

  projectSyncDialog.addEventListener('close', async () => {
    const val = projectSyncDialog.returnValue;
    projectSyncDialog.returnValue = '';
    if (val !== 'confirm') return;
    const pkey = $<HTMLSelectElement>('project-sync-ws').value;
    if (!pkey) {
      showToast('Select a shared project first');
      return;
    }
    const proj = projectsCache.find((p) => p.project_key === pkey);
    const direction = $<HTMLSelectElement>('project-sync-dir').value;
    const limit = Math.max(1, Math.min(100, Number($<HTMLInputElement>('project-sync-limit').value) || 15));
    showToast(`Sharing & syncing ${proj?.display_name || pkey}…`);
    const res = await callBackend('bridge_sync_project', {
      project_key: pkey,
      workspace_path: proj?.workspace_path || '',
      direction,
      limit,
    });
    if (res?.ok) {
      const sm = res.summary || {};
      showToast(`Project synced: →Codex ${sm.to_codex || 0}, →AGY ${sm.to_antigravity || 0}, refreshed ${sm.refreshed || 0}`);
      selectedProjectKey = pkey;
      activeTab = 'shared';
      await refreshAll();
    } else {
      showToast(res?.error || 'Project sync failed');
    }
  });

  lockDialog.addEventListener('close', async () => {
    const val = lockDialog.returnValue;
    lockDialog.returnValue = '';
    const act = pendingLockAction;
    pendingLockAction = null;
    if (val !== 'confirm' || !act) return;
    await callBackend('bridge_lock_control', {
      action: 'release',
      shared_id: act.sharedId,
    });
    showToast('Write lock released');
    await refreshAll();
  });

  tidyDialog.addEventListener('close', async () => {
    const val = tidyDialog.returnValue;
    tidyDialog.returnValue = '';
    if (val !== 'confirm') return;
    const codexDays = Math.max(0, Number($<HTMLInputElement>('tidy-codex-days').value || '30'));
    const agyDays = Math.max(0, Number($<HTMLInputElement>('tidy-agy-days').value || '14'));
    const removeDups = $<HTMLInputElement>('tidy-remove-dups').checked;
    showToast('Tidying outdated & duplicate conversations…');
    const res = await callBackend('bridge_cleanup_sessions', {
      codex_archive_days: codexDays,
      agy_archive_days: agyDays,
      remove_duplicates: removeDups,
      dry_run: false,
    });
    if (res?.ok) {
      const sm = res.summary || {};
      showToast(
        `Tidied: archived CX ${sm.codex_archived || 0}, AGY ${sm.agy_archived || 0}; deleted dups ${(sm.codex_duplicates_deleted || 0) + (sm.agy_duplicates_deleted || 0)}`,
      );
      await refreshAll();
    } else {
      showToast(res?.error || 'Cleanup finished with warnings');
      await refreshAll();
    }
  });

  deleteDialog.addEventListener('close', async () => {
    const val = deleteDialog.returnValue;
    deleteDialog.returnValue = '';
    const act = pendingDeleteAction;
    pendingDeleteAction = null;
    if (val !== 'confirm' || !act) return;
    const res = await callBackend('bridge_delete_session', act.args);
    if (res?.ok) {
      showToast(`Deleted "${act.label}"`);
      selection = null;
      detailStageEl.classList.add('hidden');
      emptyStageEl.classList.remove('hidden');
      workspaceEl.classList.remove('has-selection');
      await refreshAll();
    } else {
      showToast(res?.error || 'Delete failed');
    }
  });

  // Safari fallback for closedby="any" light dismiss
  if (!('closedBy' in HTMLDialogElement.prototype)) {
    const outside = (e: PointerEvent, dlg: HTMLDialogElement) => {
      const r = dlg.getBoundingClientRect();
      return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
    };
    for (const dlg of document.querySelectorAll<HTMLDialogElement>('dialog[closedby="any"]')) {
      let pressedOutside = false;
      dlg.addEventListener('pointerdown', (e) => {
        pressedOutside = outside(e, dlg);
      });
      dlg.addEventListener('pointerup', (e) => {
        if (pressedOutside && outside(e, dlg)) dlg.close();
      });
    }
  }
}

// ------------------------------------------------------------------
// Bootstrap
// ------------------------------------------------------------------

async function boot(): Promise<void> {
  setupEventListeners();

  if (isEmbeddedIframe) {
    const app = new App({ name: 'codex-agy-bridge', version: '0.3.0' }, {});
    // Register handlers BEFORE connect() so no initial notification is missed
    app.ontoolresult = (result: any) => {
      const sc = result?.structuredContent;
      if (sc && Array.isArray(sc.shared_sessions)) {
        stateData = sc;
        syncHarnessSpecs(sc.harnesses);
        renderList();
        if (sc.focus_shared_id) {
          selectSession({ mode: 'shared', sharedId: sc.focus_shared_id });
        }
      }
    };
    app.onhostcontextchanged = (ctx: any) => {
      if (ctx?.theme) applyDocumentTheme(ctx.theme);
      if (ctx?.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
    };

    try {
      await app.connect();
      mcpApp = app;
      hostCaps = (app.getHostCapabilities() as Record<string, unknown>) || {};
      const ctx: any = app.getHostContext();
      if (ctx?.theme) applyDocumentTheme(ctx.theme);
      if (ctx?.styles?.variables) applyHostStyleVariables(ctx.styles.variables);

      connPill.textContent = 'MCP App · Live';
      connPill.className = 'status-chip live-agy';
      modeSubtitle.textContent = 'Antigravity Embedded MCP App Console';
      await Promise.all([loadRealAppIcons(), refreshAll()]);
      // Visibility-aware gentle poll in iframe mode (skips RPCs when side panel is hidden or modal is open!)
      document.addEventListener('visibilitychange', () => {
        if (document.visibilityState === 'visible') {
          refreshAll().catch(() => {});
        }
      });
      window.setInterval(() => {
        if (document.visibilityState === 'hidden') return;
        if (document.querySelector('dialog[open]')) return;
        refreshAll().catch(() => {});
      }, 6000);
      return;
    } catch {
      // Fallback to standalone mode if not actually hosted by an MCP Apps parent
      mcpApp = null;
    }
  }

  // Standalone Companion Web Console served by BridgeDaemon on 127.0.0.1
  connPill.textContent = 'Daemon SSE · Live';
  connPill.className = 'status-chip live-codex';
  modeSubtitle.textContent = 'Standalone Companion Console (Codex / SSH)';
  await Promise.all([loadRealAppIcons(), refreshAll()]);

  if (bridgeToken && typeof EventSource !== 'undefined') {
    const es = new EventSource(`/api/events/stream?token=${encodeURIComponent(bridgeToken)}`);
    const onChange = () => {
      refreshAll().catch(() => {});
    };
    es.addEventListener('state_changed', onChange);
    es.addEventListener('lock_changed', onChange);
    es.addEventListener('queue_changed', onChange);
    es.addEventListener('turn_entered', onChange);
    es.addEventListener('turn_exited', onChange);
    es.addEventListener('auto_sync_changed', (ev: MessageEvent) => {
      try {
        const payload = JSON.parse(ev.data);
        if (typeof payload.enabled === 'boolean') {
          autoSyncState = payload;
          renderAutoSyncUI();
        }
      } catch {
        // ignore malformed SSE chunk
      }
    });
    es.onerror = () => {
      connPill.textContent = 'Reconnecting…';
      connPill.className = 'status-chip';
    };
    es.onopen = () => {
      connPill.textContent = 'Daemon SSE · Live';
      connPill.className = 'status-chip live-codex';
    };
  }
}

boot();
