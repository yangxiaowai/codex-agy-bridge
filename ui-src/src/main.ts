import './styles.css';
import {
  App,
  applyDocumentTheme,
  applyHostStyleVariables,
} from '@modelcontextprotocol/ext-apps';

type AppKind = 'codex' | 'antigravity';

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
let lastTimelineTitle = '';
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
const folderOpenState: Record<'both' | 'codex' | 'antigravity', boolean> = {
  both: true,
  codex: true,
  antigravity: true,
};
const projectOpenState: Record<string, boolean> = {};
const projectBucketOpenState: Record<string, boolean> = {};

function isWithinTimeWindow(updatedAtMs: number): boolean {
  if (!timeFilterDays || timeFilterDays <= 0) return true;
  if (!updatedAtMs || updatedAtMs <= 0) return true;
  return Date.now() - updatedAtMs <= timeFilterDays * 86400_000;
}

type ProjectBucketItem =
  | { kind: 'shared'; updated_at_ms: number; session: SharedSession }
  | { kind: 'native'; updated_at_ms: number; item: NativeItem };

function getProjectSessionBuckets(
  p: ProjectInfo,
  q: string,
): Record<'both' | 'codex' | 'antigravity', ProjectBucketItem[]> {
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

  const buckets: Record<'both' | 'codex' | 'antigravity', ProjectBucketItem[]> = {
    both: [],
    codex: [],
    antigravity: [],
  };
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
    const contrib: AppKind[] =
      s.contributing_apps && s.contributing_apps.length > 0
        ? s.contributing_apps
        : Array.from(new Set(s.bindings.map((b) => b.app_kind)));
    const hasCx = contrib.includes('codex');
    const hasAg = contrib.includes('antigravity');
    const entry: ProjectBucketItem = { kind: 'shared', updated_at_ms: s.updated_at_ms || 0, session: s };
    if (hasCx && hasAg) buckets.both.push(entry);
    else if (hasCx) buckets.codex.push(entry);
    else buckets.antigravity.push(entry);
  }

  for (const t of stateData.codex_threads) {
    if (boundCodexIds.has(t.native_id) || t.shared_id) continue;
    if (!matchWs(t.workspace_path)) continue;
    if (!q && !isWithinTimeWindow(t.updated_at_ms || 0)) continue;
    if (!matchQuery(t.title, t.native_id)) continue;
    buckets.codex.push({ kind: 'native', updated_at_ms: t.updated_at_ms || 0, item: t });
  }

  for (const c of stateData.antigravity_conversations) {
    if (boundAgyIds.has(c.native_id) || c.shared_id) continue;
    if (!matchWs(c.workspace_path)) continue;
    if (!q && !isWithinTimeWindow(c.updated_at_ms || 0)) continue;
    if (!matchQuery(c.title, c.native_id)) continue;
    buckets.antigravity.push({ kind: 'native', updated_at_ms: c.updated_at_ms || 0, item: c });
  }

  for (const key of ['both', 'codex', 'antigravity'] as const) {
    buckets[key].sort((a, b) => b.updated_at_ms - a.updated_at_ms);
  }
  return buckets;
}

function buildCompactSessionButton(entry: ProjectBucketItem, bucketApps: AppKind[]): HTMLButtonElement {
  const btn = el('button', 'session-card');
  btn.type = 'button';

  if (entry.kind === 'shared') {
    const s = entry.session;
    if (selection?.mode === 'shared' && selection.sharedId === s.shared_id) {
      btn.classList.add('selected');
    }
    const top = el('div', 'card-top');
    const titleWrap = el('div', 'card-title-wrap');
    titleWrap.appendChild(createOriginIcons(bucketApps, true));
    titleWrap.appendChild(el('span', 'card-title', cleanDisplayTitle(s.title)));
    top.appendChild(titleWrap);
    if (s.lock?.locked && s.lock.lease) {
      const who = s.lock.lease.holder_app === 'codex' ? 'Codex' : 'AGY';
      top.appendChild(el('span', 'pill pill-locked', `🔒 ${who}`));
    }
    btn.appendChild(top);

    const meta = el('div', 'card-meta');
    for (const b of s.bindings) {
      const cls = b.app_kind === 'codex' ? 'pill pill-codex' : 'pill pill-agy';
      const sym = b.sync_state === 'behind' ? `↻${b.unsynced_peer_events || ''}` : '✓';
      const lbl = b.app_kind === 'codex' ? 'Codex' : 'AGY';
      meta.appendChild(el('span', cls, `${lbl} #${shortId(b.native_id)} ${sym}`));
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
  top.appendChild(el('span', 'pill pill-muted', item.native_active ? 'Active' : 'Local'));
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
const timelineEl = $<HTMLDivElement>('timeline');
const promptInput = $<HTMLTextAreaElement>('prompt-input');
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

function shortId(id: string): string {
  return id ? id.slice(0, 8) : 'unknown';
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

async function loadRealAppIcons(): Promise<void> {
  try {
    const health = await callBackend('bridge_health', {});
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
        renderList();
      }
    }
  } catch {
    // Graceful fallback to inline SVG icons
  }
}

function createAppSvgIcon(kind: AppKind, small = false): HTMLSpanElement {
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
  const set = new Set(apps);
  const hasCx = set.has('codex');
  const hasAg = set.has('antigravity');
  const wrap = el('span', `origin-icons${hasCx && hasAg ? ' dual' : ''}`);
  if (hasCx) wrap.appendChild(createAppSvgIcon('codex', small));
  if (hasAg) wrap.appendChild(createAppSvgIcon('antigravity', small));
  if (hasCx && hasAg) {
    wrap.title = 'Edited in both Codex & Antigravity';
  } else if (hasCx) {
    wrap.title = 'OpenAI Codex';
  } else if (hasAg) {
    wrap.title = 'Google Antigravity';
  }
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
  sessionListEl.replaceChildren();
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
        const b = getProjectSessionBuckets(p, q);
        return b.both.length + b.codex.length + b.antigravity.length > 0;
      }
      const b = getProjectSessionBuckets(p, '');
      const visibleCount = b.both.length + b.codex.length + b.antigravity.length;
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

    const bucketSpecs: Array<{ key: 'both' | 'codex' | 'antigravity'; label: string; apps: AppKind[] }> = [
      { key: 'both', label: 'Codex + Antigravity', apps: ['codex', 'antigravity'] },
      { key: 'codex', label: 'Codex', apps: ['codex'] },
      { key: 'antigravity', label: 'Antigravity', apps: ['antigravity'] },
    ];

    for (let idx = 0; idx < projs.length; idx++) {
      const p = projs[idx];
      const nameMatchesQ =
        !q ||
        (p.display_name || '').toLowerCase().includes(q) ||
        (p.codex_name || '').toLowerCase().includes(q) ||
        (p.agy_name || '').toLowerCase().includes(q);
      const buckets = getProjectSessionBuckets(p, nameMatchesQ ? '' : q);
      const totalInProj = buckets.both.length + buckets.codex.length + buckets.antigravity.length;

      const projDet = document.createElement('details');
      projDet.className = `project-folder${selectedProjectKey === p.project_key ? ' active-project' : ''}`;
      if (projectOpenState[p.project_key] === undefined) {
        projectOpenState[p.project_key] = idx === 0 || Boolean(selectedProjectKey) || Boolean(q);
      }
      projDet.open = Boolean(q) || projectOpenState[p.project_key];

      const summary = document.createElement('summary');
      summary.className = 'project-folder-summary';
      const pApps: AppKind[] =
        p.contributing_apps && p.contributing_apps.length > 0
          ? p.contributing_apps
          : [
              ...(p.codex_count > 0 || p.codex_name ? (['codex'] as AppKind[]) : []),
              ...(p.antigravity_count > 0 || p.agy_name ? (['antigravity'] as AppKind[]) : []),
            ];

      if (p.names_differ && p.codex_name && p.agy_name) {
        const dual = el('div', 'dual-name-row');
        const cxRow = el('div', 'app-name-chip');
        cxRow.appendChild(createAppSvgIcon('codex', true));
        cxRow.appendChild(el('span', '', p.codex_name));
        const agRow = el('div', 'app-name-chip');
        agRow.appendChild(createAppSvgIcon('antigravity', true));
        agRow.appendChild(el('span', '', p.agy_name));
        dual.append(cxRow, agRow);
        summary.appendChild(dual);
      } else {
        summary.appendChild(createOriginIcons(pApps, true));
        summary.appendChild(el('span', 'folder-label', p.display_name || p.name));
      }
      summary.appendChild(el('span', 'folder-count', String(totalInProj || p.shared_count + p.codex_unbound + p.antigravity_unbound)));
      projDet.appendChild(summary);

      projDet.addEventListener('toggle', () => {
        projectOpenState[p.project_key] = projDet.open;
        syncProjToggleLabel();
      });

      // Project metadata & quick Sync button bar
      const metaRow = el('div', 'project-folder-meta-row');
      const pills = el('div', 'card-meta');
      pills.appendChild(el('span', 'pill pill-codex', `Codex ${p.codex_count}${p.codex_unbound ? ` (+${p.codex_unbound})` : ''}`));
      pills.appendChild(el('span', 'pill pill-agy', `AGY ${p.antigravity_count}${p.antigravity_unbound ? ` (+${p.antigravity_unbound})` : ''}`));
      pills.appendChild(el('span', 'pill pill-muted', `Shared ${p.shared_count}`));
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

      // Nested 3 collapsible cards INSIDE this project: Codex + Antigravity, Codex, Antigravity!
      const bucketWrap = el('div', 'project-folder-buckets');
      for (const spec of bucketSpecs) {
        const list = buckets[spec.key];
        const bKey = `${p.project_key}::${spec.key}`;
        const bDet = document.createElement('details');
        bDet.className = `project-bucket-card bucket-${spec.key}`;
        if (projectBucketOpenState[bKey] === undefined) {
          projectBucketOpenState[bKey] = list.length > 0 && (spec.key === 'both' || idx === 0);
        }
        bDet.open = (Boolean(q) && list.length > 0) || (list.length > 0 && projectBucketOpenState[bKey]);

        const bSum = document.createElement('summary');
        bSum.appendChild(createOriginIcons(spec.apps, true));
        bSum.appendChild(el('span', 'folder-label', spec.label));
        bSum.appendChild(el('span', 'folder-count', String(list.length)));
        bDet.appendChild(bSum);

        bDet.addEventListener('toggle', () => {
          projectBucketOpenState[bKey] = bDet.open;
        });

        if (list.length === 0) {
          bDet.appendChild(el('p', 'project-bucket-empty', `No ${spec.label} conversations in this project.`));
        } else {
          const bBody = el('div', 'folder-body');
          for (const entry of list) {
            bBody.appendChild(buildCompactSessionButton(entry, spec.apps));
          }
          bDet.appendChild(bBody);
        }
        bucketWrap.appendChild(bDet);
      }

      const roots = p.workspace_paths && p.workspace_paths.length > 0 ? p.workspace_paths : [p.workspace_path];
      const rootBox = el('div', 'project-roots');
      for (const r of roots.slice(0, 2)) {
        if (r) rootBox.appendChild(el('span', '', r));
      }
      if (roots.length > 2) rootBox.appendChild(el('span', '', `+${roots.length - 2} more path(s)`));
      bucketWrap.appendChild(rootBox);

      projDet.appendChild(bucketWrap);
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

    // Group into 3 collapsible native <details> folders: Codex + Antigravity, Codex, Antigravity
    const buckets: Record<'both' | 'codex' | 'antigravity', SharedSession[]> = {
      both: [],
      codex: [],
      antigravity: [],
    };
    for (const s of items) {
      const contrib: AppKind[] =
        s.contributing_apps && s.contributing_apps.length > 0
          ? s.contributing_apps
          : Array.from(new Set(s.bindings.map((b) => b.app_kind)));
      const hasCx = contrib.includes('codex');
      const hasAg = contrib.includes('antigravity');
      if (hasCx && hasAg) buckets.both.push(s);
      else if (hasCx) buckets.codex.push(s);
      else buckets.antigravity.push(s);
    }

    const folderSpecs: Array<{ key: 'both' | 'codex' | 'antigravity'; label: string; apps: AppKind[] }> = [
      { key: 'both', label: 'Codex + Antigravity', apps: ['codex', 'antigravity'] },
      { key: 'codex', label: 'Codex', apps: ['codex'] },
      { key: 'antigravity', label: 'Antigravity', apps: ['antigravity'] },
    ];
    const activeSpecs = folderSpecs.filter((f) => buckets[f.key].length > 0);

    const toolbar = el('div', 'folder-toolbar');
    toolbar.appendChild(el('span', 'folder-toolbar-hint', `${items.length} synced in ${activeSpecs.length} folder(s)`));
    const toggleAllBtn = el('button', 'btn btn-ghost btn-xs');
    toggleAllBtn.type = 'button';
    const syncToggleBtnLabel = () => {
      const allOpen = activeSpecs.every((f) => folderOpenState[f.key]);
      toggleAllBtn.setAttribute('aria-expanded', String(allOpen));
      toggleAllBtn.textContent = allOpen ? 'Collapse all' : 'Expand all';
    };
    syncToggleBtnLabel();
    toolbar.appendChild(toggleAllBtn);
    sessionListEl.appendChild(toolbar);

    const folderGroup = el('section', 'session-folders');
    folderGroup.setAttribute('aria-label', 'Synced session folders');
    const detailEls: Array<{ key: 'both' | 'codex' | 'antigravity'; det: HTMLDetailsElement }> = [];

    for (const spec of activeSpecs) {
      const list = buckets[spec.key];
      const det = document.createElement('details');
      det.className = 'origin-folder';
      det.open = folderOpenState[spec.key];

      const summary = document.createElement('summary');
      summary.appendChild(createOriginIcons(spec.apps, true));
      summary.appendChild(el('span', 'folder-label', spec.label));
      summary.appendChild(el('span', 'folder-count', String(list.length)));
      det.appendChild(summary);

      det.addEventListener('toggle', () => {
        folderOpenState[spec.key] = det.open;
        syncToggleBtnLabel();
      });

      const body = el('div', 'folder-body');
      for (const s of list) {
        const btn = el('button', 'session-card');
        btn.type = 'button';
        if (selection?.mode === 'shared' && selection.sharedId === s.shared_id) {
          btn.classList.add('selected');
        }
        const top = el('div', 'card-top');
        const titleWrap = el('div', 'card-title-wrap');
        titleWrap.appendChild(createOriginIcons(spec.apps, true));
        titleWrap.appendChild(el('span', 'card-title', cleanDisplayTitle(s.title)));
        top.appendChild(titleWrap);
        if (s.lock?.locked && s.lock.lease) {
          const who = s.lock.lease.holder_app === 'codex' ? 'Codex' : 'AGY';
          const dtag = s.lock.lease.holder_device_name ? `@${s.lock.lease.holder_device_name}` : '';
          top.appendChild(el('span', 'pill pill-locked', `🔒 ${who}${dtag}`));
        }
        btn.appendChild(top);

        const meta = el('div', 'card-meta');
        for (const b of s.bindings) {
          const cls = b.app_kind === 'codex' ? 'pill pill-codex' : 'pill pill-agy';
          const sym = b.sync_state === 'behind' ? `↻${b.unsynced_peer_events || ''}` : '✓';
          const lbl = b.app_kind === 'codex' ? 'Codex' : 'AGY';
          const dtag = b.device_name ? `@${b.device_name}` : '';
          meta.appendChild(el('span', cls, `${lbl}${dtag} #${shortId(b.native_id)} ${sym}`));
        }
        if (s.repo_fingerprint) {
          meta.appendChild(el('span', 'mono', s.repo_fingerprint));
        } else if (s.workspace_path) {
          meta.appendChild(el('span', 'mono', baseName(s.workspace_path)));
        }
        meta.appendChild(el('span', '', relTime(s.updated_at_ms)));
        btn.appendChild(meta);
        btn.addEventListener('click', () => selectSession({ mode: 'shared', sharedId: s.shared_id }));
        body.appendChild(btn);
      }

      det.appendChild(body);
      folderGroup.appendChild(det);
      detailEls.push({ key: spec.key, det });
    }

    toggleAllBtn.addEventListener('click', () => {
      const expand = toggleAllBtn.getAttribute('aria-expanded') !== 'true';
      for (const item of detailEls) {
        folderOpenState[item.key] = expand;
        item.det.open = expand;
      }
      syncToggleBtnLabel();
    });

    sessionListEl.appendChild(folderGroup);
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
}

// ------------------------------------------------------------------
// Rendering: Timeline & Lock Bar
// ------------------------------------------------------------------

async function selectSession(sel: Selection): Promise<void> {
  selection = sel;
  workspaceEl.classList.add('has-selection');
  emptyStageEl.classList.add('hidden');
  detailStageEl.classList.remove('hidden');
  renderList();

  // Default handoff target to the opposite app for standalone sessions
  if (sel.mode === 'standalone') {
    setTargetApp(sel.appKind === 'codex' ? 'antigravity' : 'codex');
  }

  timelineEl.replaceChildren(el('p', 'card-meta', 'Loading timeline…'));
  dockFeedback.textContent = '';

  const args =
    sel.mode === 'shared'
      ? { shared_id: sel.sharedId, limit: 100 }
      : { app_kind: sel.appKind, native_id: sel.nativeId, limit: 100 };
  const data = await callBackend('bridge_read_timeline', args);
  if (!data?.ok) {
    timelineEl.replaceChildren(el('p', 'card-meta', data?.error || 'Failed to load timeline.'));
    return;
  }

  renderDetail(data);
}

function renderDetail(data: any): void {
  const sess = data.session || {};
  const isShared = data.mode === 'shared';
  lastTimelineTitle = sess.title || 'Session';
  lastTimelineEvents = data.events || [];
  detailTitleEl.replaceChildren();
  const detailApps: AppKind[] = isShared
    ? (sess.contributing_apps && sess.contributing_apps.length > 0
        ? sess.contributing_apps
        : Array.from(new Set(((sess.bindings || []) as Binding[]).map((b) => b.app_kind))))
    : [sess.app_kind || (selection?.mode === 'standalone' ? selection.appKind : 'codex')];
  detailTitleEl.appendChild(createOriginIcons(detailApps));
  detailTitleEl.appendChild(el('span', '', lastTimelineTitle));

  // Peer pills
  detailPeersEl.replaceChildren();
  if (isShared) {
    const bindings: Binding[] = sess.bindings || [];
    for (const b of bindings) {
      const cls = b.app_kind === 'codex' ? 'pill pill-codex' : 'pill pill-agy';
      const label = b.app_kind === 'codex' ? 'Codex' : 'Antigravity';
      const dtag = b.device_name ? `@${b.device_name}` : '';
      detailPeersEl.appendChild(el('span', cls, `${label}${dtag} · #${shortId(b.native_id)}`));
    }
    if (sess.repo_fingerprint) {
      detailPeersEl.appendChild(el('span', 'pill pill-muted mono', sess.repo_fingerprint));
    }
    detailPeersEl.appendChild(el('span', 'pill pill-muted mono', `shared:${shortId(sess.shared_id)}`));
  } else {
    const kind: AppKind = sess.app_kind || (selection?.mode === 'standalone' ? selection.appKind : 'codex');
    const nid: string = sess.native_id || (selection?.mode === 'standalone' ? selection.nativeId : '');
    detailPeersEl.appendChild(
      el('span', kind === 'codex' ? 'pill pill-codex' : 'pill pill-agy', `${kind} · #${shortId(nid)} (unbound)`),
    );
    const promoteBtn = el('button', 'btn btn-sm', 'Promote to Shared');
    promoteBtn.type = 'button';
    promoteBtn.addEventListener('click', async () => {
      const res = await callBackend('bridge_bind_sessions', {
        codex_thread_id: kind === 'codex' ? nid : undefined,
        agy_conversation_id: kind === 'antigravity' ? nid : undefined,
      });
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
    const who = lock.lease.holder_app === 'codex' ? 'Codex' : 'Antigravity';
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
    lockBarEl.className = 'lock-bar lock-idle';
    const qCount = (data.queue || []).length;
    lockTextEl.textContent =
      qCount > 0
        ? `Write lock: Idle · ${qCount} queued message(s) waiting`
        : 'Write lock: Idle — safe to send from Codex or Antigravity';
  } else {
    lockBarEl.className = 'lock-bar lock-idle';
    lockTextEl.textContent = sess.native_active
      ? 'Native session currently active — promote to shared to enforce cross-app locking'
      : 'Standalone session — switch & sync below to bind automatically';
  }

  // Timeline events
  timelineEl.replaceChildren();
  if (lastTimelineEvents.length === 0) {
    timelineEl.appendChild(el('p', 'card-meta', 'No recorded turns yet in this session.'));
  } else {
    for (const ev of lastTimelineEvents) {
      const card = el(
        'article',
        `event-card origin-${ev.origin_app} role-${ev.role}`,
      );
      const head = el('div', 'event-head');
      const originWrap = el('div', 'event-origin');
      originWrap.appendChild(createAppSvgIcon(ev.origin_app, true));
      originWrap.appendChild(
        el(
          'span',
          ev.origin_app === 'codex' ? 'pill pill-codex' : 'pill pill-agy',
          ev.origin_app === 'codex' ? 'Codex' : 'Antigravity',
        ),
      );
      const gitTag = ev.git_branch || ev.git_sha ? `git:${ev.git_branch || ''}${ev.git_sha ? '@' + ev.git_sha : ''}` : '';
      const provenance = [
        ev.origin_device_name ? `@${ev.origin_device_name}` : '',
        ev.origin_client && ev.origin_client !== ev.origin_app ? ev.origin_client : '',
        `#${shortId(ev.origin_native_id)}`,
        ev.model || '',
        gitTag,
        ev.role.toUpperCase(),
      ]
        .filter(Boolean)
        .join(' · ');
      originWrap.appendChild(el('span', 'mono', provenance));
      head.appendChild(originWrap);

      const rightMeta = el(
        'span',
        'mono',
        `seq #${ev.seq}${ev.created_at_ms ? ' · ' + new Date(ev.created_at_ms).toLocaleTimeString() : ''}`,
      );
      head.appendChild(rightMeta);
      card.appendChild(head);

      if (ev.role === 'tool_summary') {
        const det = el('details', 'tool-details');
        det.appendChild(
          el('summary', '', `Tool activity (${(ev.changed_files || []).length} file(s) touched)`),
        );
        det.appendChild(el('pre', '', ev.content_md));
        card.appendChild(det);
      } else {
        card.appendChild(el('p', 'event-body', ev.content_md));
      }

      if (ev.changed_files && ev.changed_files.length > 0) {
        const chips = el('div', 'file-chips');
        for (const f of ev.changed_files.slice(0, 10)) {
          chips.appendChild(el('span', 'file-chip', baseName(f)));
        }
        card.appendChild(chips);
      }
      timelineEl.appendChild(card);
    }
    timelineEl.scrollTop = timelineEl.scrollHeight;
  }

  renderDockExtras();
}

function renderDockExtras(): void {
  dockExtras.replaceChildren();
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
  cxSel.replaceChildren(new Option('— None (bind later) —', ''));
  for (const t of stateData.codex_threads) {
    cxSel.appendChild(new Option(`[#${shortId(t.native_id)}] ${t.title}`, t.native_id));
  }
  agSel.replaceChildren(new Option('— None (bind later) —', ''));
  for (const c of stateData.antigravity_conversations) {
    agSel.appendChild(new Option(`[#${shortId(c.native_id)}] ${c.title}`, c.native_id));
  }
  $<HTMLInputElement>('pair-title').value = '';
  pairDialog.showModal();
}

async function runHandoff(queueOnly = false): Promise<void> {
  if (!selection) return;
  const prompt = promptInput.value.trim();

  if (queueOnly) {
    if (selection.mode !== 'shared' || !prompt) {
      dockFeedback.textContent = 'Queue requires a bound shared session and non-empty message.';
      return;
    }
    const res = await callBackend('bridge_queue_message', {
      shared_id: selection.sharedId,
      target_app: targetApp,
      message_text: prompt,
    });
    if (res?.ok) {
      promptInput.value = '';
      dockFeedback.textContent = `Queued message #${res.queue_item?.id} for ${targetApp}.`;
      showToast('Message added to bridge queue');
      await refreshAll();
    } else {
      dockFeedback.textContent = res?.error || 'Queue failed.';
    }
    return;
  }

  dockFeedback.textContent = `Switching to ${targetApp}…`;
  const args: Record<string, unknown> = {
    target_app: targetApp,
    prompt,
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

  $('search-input').addEventListener('input', (e) => {
    searchTerm = (e.target as HTMLInputElement).value;
    renderList();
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

  $('btn-handoff').addEventListener('click', () => runHandoff(false));
  $('btn-queue').addEventListener('click', () => runHandoff(true));

  pairDialog.addEventListener('close', async () => {
    const val = pairDialog.returnValue;
    pairDialog.returnValue = '';
    if (val !== 'confirm') return;
    const codexId = $<HTMLSelectElement>('pair-codex-select').value || undefined;
    const agyId = $<HTMLSelectElement>('pair-agy-select').value || undefined;
    const title = $<HTMLInputElement>('pair-title').value.trim();
    if (!codexId && !agyId) {
      showToast('Pick at least one Codex or Antigravity session');
      return;
    }
    const res = await callBackend('bridge_bind_sessions', {
      codex_thread_id: codexId,
      agy_conversation_id: agyId,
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
    const app = new App({ name: 'codex-agy-bridge', version: '0.2.0' }, {});
    // Register handlers BEFORE connect() so no initial notification is missed
    app.ontoolresult = (result: any) => {
      const sc = result?.structuredContent;
      if (sc && Array.isArray(sc.shared_sessions)) {
        stateData = sc;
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
      // Poll gently in iframe mode (CSP blocks EventSource)
      window.setInterval(() => {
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
