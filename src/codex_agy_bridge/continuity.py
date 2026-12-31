"""Task Continuity Engine: prevents task interruption when switching coding agent harnesses.

Extracts a structured, injection-safe Task Continuity Capsule from conversation events
and live workspace Git state so any target harness (Codex, Antigravity, Claude Code,
Gemini CLI, Cursor, etc.) immediately understands:
1. The user's active goal (and initial session objective),
2. Whether the previous harness finished cleanly or stopped/interrupted mid-task,
3. Completed vs remaining checklist items / next steps,
4. Files modified in recent turns + live uncommitted working-tree changes (`git status`),
5. A ready-to-send continuation prompt so the user can resume with 1 click.
"""

from __future__ import annotations

import os
import re
import subprocess
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from .config import normalize_workspace_path
from .harness import get_known_harness_spec

_CHECKBOX_RE = re.compile(r"^\s*[-*]\s*\[([ xX✓✔])\]\s+(.+)$")
_NEXT_STEP_HEADING_RE = re.compile(
    r"^\s*(?:#{1,4}\s*)?(?:next\s+steps?|remaining\s+(?:steps?|tasks?|work)|todo|待办|待完成|下一步|接下来|后续步骤)[:：]?\s*$",
    re.IGNORECASE,
)
_LIST_ITEM_RE = re.compile(r"^\s*(?:[-*]|\d+[.)])\s+(.+)$")
_INTERRUPTED_HINT_RE = re.compile(
    r"\[(?:Turn interrupted|Interrupted before|任务中断|未完成)\b|<turn_aborted>|rate[ -]?limit|quota exceeded",
    re.IGNORECASE,
)

_DIRTY_GIT_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_DIRTY_GIT_LOCK = threading.Lock()


def probe_workspace_working_tree(
    workspace_path: str,
    use_cache: bool = True,
    ttl_sec: float = 12.0,
) -> Dict[str, Any]:
    """Fast, TTL-cached Git working-tree status probe (branch, HEAD SHA, dirty file list)."""
    norm = normalize_workspace_path(workspace_path)
    empty: Dict[str, Any] = {
        "is_git_repo": False,
        "git_branch": "",
        "git_sha": "",
        "dirty_count": 0,
        "dirty_files": [],
    }
    if not norm or not os.path.isdir(norm):
        return dict(empty)

    now_mono = time.monotonic()
    if use_cache and ttl_sec > 0:
        with _DIRTY_GIT_LOCK:
            cached = _DIRTY_GIT_CACHE.get(norm)
            if cached is not None and (now_mono - cached[0]) < ttl_sec:
                return {**cached[1], "dirty_files": list(cached[1].get("dirty_files") or [])}

    def _git(*args: str) -> Optional[str]:
        try:
            proc = subprocess.run(
                ["git", "-C", norm, *args],
                capture_output=True,
                text=True,
                timeout=1.2,
            )
            return proc.stdout if proc.returncode == 0 else None
        except Exception:
            return None

    branch_out = _git("rev-parse", "--abbrev-ref", "HEAD")
    if branch_out is None:
        if use_cache and ttl_sec > 0:
            with _DIRTY_GIT_LOCK:
                _DIRTY_GIT_CACHE[norm] = (now_mono, dict(empty))
        return dict(empty)

    sha_out = _git("rev-parse", "--short=8", "HEAD") or ""
    porcelain = _git("status", "--porcelain") or ""
    dirty_files: List[str] = []
    for raw_ln in porcelain.splitlines():
        if len(raw_ln) < 4:
            continue
        status_code = raw_ln[:2].strip() or "?"
        rel_path = raw_ln[3:].strip()
        if " -> " in rel_path:
            rel_path = rel_path.split(" -> ", 1)[1].strip()
        if rel_path.startswith('"') and rel_path.endswith('"') and len(rel_path) >= 2:
            rel_path = rel_path[1:-1]
        if rel_path:
            dirty_files.append(f"{status_code} {rel_path}")

    result: Dict[str, Any] = {
        "is_git_repo": True,
        "git_branch": branch_out.strip(),
        "git_sha": sha_out.strip(),
        "dirty_count": len(dirty_files),
        "dirty_files": dirty_files[:20],
    }
    if use_cache and ttl_sec > 0:
        with _DIRTY_GIT_LOCK:
            _DIRTY_GIT_CACHE[norm] = (now_mono, result)
    return {**result, "dirty_files": list(result["dirty_files"])}


def _harness_label(kind: str) -> str:
    spec = get_known_harness_spec(kind)
    if spec is not None:
        return spec.short_tag
    s = str(kind or "").strip()
    return s.capitalize() if s else "Peer"


def _extract_checklist_and_next_steps(markdown_texts: List[str]) -> Tuple[List[str], List[str]]:
    """Extract (`pending_items`, `completed_items`) from recent assistant Markdown messages."""
    pending: List[str] = []
    completed: List[str] = []
    seen_p: set[str] = set()
    seen_c: set[str] = set()

    for md in reversed(markdown_texts[-4:]):
        in_next_section = False
        for raw_ln in (md or "").splitlines():
            ln = raw_ln.strip()
            if not ln:
                continue
            m_cb = _CHECKBOX_RE.match(raw_ln)
            if m_cb:
                done = m_cb.group(1).strip() != ""
                item_txt = re.sub(r"[`*_]+", "", m_cb.group(2)).strip()[:180]
                if not item_txt:
                    continue
                low = item_txt.lower()
                if done:
                    if low not in seen_c and low not in seen_p:
                        seen_c.add(low)
                        completed.append(item_txt)
                else:
                    if low not in seen_p and low not in seen_c:
                        seen_p.add(low)
                        pending.append(item_txt)
                continue

            if _NEXT_STEP_HEADING_RE.match(ln):
                in_next_section = True
                continue
            if in_next_section:
                if ln.startswith("#"):
                    in_next_section = False
                    continue
                m_li = _LIST_ITEM_RE.match(raw_ln)
                if m_li:
                    item_txt = m_li.group(1).strip()[:180]
                    low = item_txt.lower()
                    if item_txt and low not in seen_p:
                        seen_p.add(low)
                        pending.append(item_txt)
                elif len(pending) > 0:
                    in_next_section = False

        if pending:
            break

    return pending[:8], completed[:6]


def build_task_continuity_brief(
    events: List[Dict[str, Any]],
    workspace_path: str = "",
    probe_git: bool = True,
) -> Dict[str, Any]:
    """Synthesize a structured task continuity state from chronological session events."""
    if not events:
        return {
            "has_context": False,
            "turn_outcome": "empty",
            "needs_continuation": False,
            "active_user_goal": "",
            "initial_user_goal": "",
            "last_harness": "",
            "last_harness_label": "",
            "last_model": "",
            "last_assistant_summary": "",
            "pending_tasks": [],
            "completed_tasks": [],
            "recently_touched_files": [],
            "git_state": probe_workspace_working_tree(workspace_path) if (probe_git and workspace_path) else {},
            "resume_prompt": "",
        }

    user_events = [e for e in events if str(e.get("role") or "") == "user" and str(e.get("content_md") or "").strip()]
    asst_events = [e for e in events if str(e.get("role") or "") == "assistant" and str(e.get("content_md") or "").strip()]

    initial_goal = " ".join(str(user_events[0]["content_md"]).split())[:280] if user_events else ""
    active_goal_raw = str(user_events[-1]["content_md"]).strip() if user_events else ""
    active_goal = " ".join(active_goal_raw.split())[:420]

    last_ev = events[-1]
    last_harness = str(last_ev.get("origin_app") or "")
    last_label = _harness_label(last_harness)
    last_model = next((str(e.get("model") or "") for e in reversed(events) if e.get("model")), "")

    # Determine whether the last user request was left unanswered / interrupted mid-turn!
    last_user_idx = -1
    for idx in range(len(events) - 1, -1, -1):
        if str(events[idx].get("role") or "") == "user" and str(events[idx].get("content_md") or "").strip():
            last_user_idx = idx
            break

    trailing_after_user = events[last_user_idx + 1 :] if last_user_idx >= 0 else events
    trailing_asst = [
        e for e in trailing_after_user
        if str(e.get("role") or "") == "assistant" and str(e.get("content_md") or "").strip()
    ]
    trailing_tools = [
        e for e in trailing_after_user
        if str(e.get("role") or "") == "tool_summary" and str(e.get("content_md") or "").strip()
    ]
    has_interrupt_marker = any(
        _INTERRUPTED_HINT_RE.search(str(e.get("content_md") or ""))
        for e in (trailing_after_user or events[-2:])
    )

    pending_tasks, completed_tasks = _extract_checklist_and_next_steps(
        [str(e.get("content_md") or "") for e in asst_events]
    )

    if last_user_idx >= 0 and not trailing_asst:
        turn_outcome = "interrupted_mid_turn" if (trailing_tools or has_interrupt_marker) else "unanswered_user_prompt"
    elif has_interrupt_marker:
        turn_outcome = "interrupted_mid_turn"
    elif pending_tasks:
        turn_outcome = "has_pending_subtasks"
    else:
        turn_outcome = "completed"

    needs_continuation = turn_outcome in ("interrupted_mid_turn", "unanswered_user_prompt", "has_pending_subtasks")

    # Collect recently modified files (most recent first)
    recent_files: List[str] = []
    seen_files: set[str] = set()
    for ev in reversed(events[-30:]):
        for f in reversed(ev.get("changed_files") or []):
            fs = str(f).strip()
            if fs and fs not in seen_files:
                seen_files.add(fs)
                recent_files.append(fs)
                if len(recent_files) >= 12:
                    break
        if len(recent_files) >= 12:
            break

    last_asst_summary = ""
    if asst_events:
        raw_last = re.sub(r"<details>[\s\S]*?</details>", "", str(asst_events[-1]["content_md"]), flags=re.IGNORECASE).strip()
        last_asst_summary = " ".join(raw_last.split())[:320]

    git_state = probe_workspace_working_tree(workspace_path) if (probe_git and workspace_path) else {}

    # Craft a crisp, actionable continuation prompt for 1-click harness takeover
    if turn_outcome in ("interrupted_mid_turn", "unanswered_user_prompt") and active_goal:
        if trailing_tools or recent_files:
            files_hint = ", ".join(os.path.basename(p) for p in recent_files[:5])
            resume_prompt = (
                f"Continue and complete the interrupted task from {last_label} without redoing already-applied edits"
                + (f" ({files_hint})" if files_hint else "")
                + f": {active_goal[:240]}"
            )
        else:
            resume_prompt = f"Continue and complete this pending request from {last_label}: {active_goal[:260]}"
    elif pending_tasks:
        next_item = pending_tasks[0]
        resume_prompt = f"Continue from {last_label}'s progress and execute the remaining steps (starting with: {next_item[:160]})."
    elif active_goal:
        resume_prompt = f"Review the latest progress from {last_label} and continue working on: {active_goal[:220]}"
    else:
        resume_prompt = "Continue the current task from the synced peer session context."

    return {
        "has_context": True,
        "turn_outcome": turn_outcome,
        "needs_continuation": needs_continuation,
        "active_user_goal": active_goal,
        "initial_user_goal": initial_goal if initial_goal != active_goal else "",
        "last_harness": last_harness,
        "last_harness_label": last_label,
        "last_model": last_model,
        "last_assistant_summary": last_asst_summary,
        "trailing_tool_steps": sum(
            len([ln for ln in str(te.get("content_md") or "").splitlines() if ln.strip()])
            for te in trailing_tools
        ),
        "pending_tasks": pending_tasks,
        "completed_tasks": completed_tasks,
        "recently_touched_files": recent_files,
        "git_state": git_state,
        "resume_prompt": resume_prompt,
    }


def format_task_continuity_xml(brief: Dict[str, Any], target_app: str = "") -> str:
    """Format a structured `<task_continuity_capsule>` block for seamless cross-harness model takeover."""
    if not brief or not brief.get("has_context"):
        return ""

    target_lbl = _harness_label(target_app) if target_app else "Active Harness"
    last_lbl = brief.get("last_harness_label") or "Peer"
    last_model = brief.get("last_model") or ""
    outcome = str(brief.get("turn_outcome") or "completed")

    lines: List[str] = [
        f'<task_continuity_capsule from_harness="{brief.get("last_harness", "")}" to_harness="{target_app}" status="{outcome}">',
        f"HANDOFF GUIDANCE FOR {target_lbl.upper()}: You are taking over an active engineering session from {last_lbl}"
        + (f" ({last_model})" if last_model else "")
        + ". Maintain seamless task continuity — do NOT restart from scratch or re-ask questions already answered below.",
    ]

    if outcome == "interrupted_mid_turn":
        steps_n = int(brief.get("trailing_tool_steps") or 0)
        lines.append(
            f"IMPORTANT — UNFINISHED TURN: {last_lbl} stopped/interrupted mid-turn after {steps_n} tool step(s) before producing a final completion. "
            "Inspect any uncommitted edits on disk first, preserve valid partial work, and finish the user's active goal."
        )
    elif outcome == "unanswered_user_prompt":
        lines.append(
            f"IMPORTANT — PENDING USER REQUEST: The user submitted a request in {last_lbl} that has not been answered yet. Fulfill it directly."
        )
    elif outcome == "has_pending_subtasks":
        lines.append(
            f"CONTINUATION STATE: {last_lbl} completed an earlier phase and left explicit remaining checklist items below."
        )

    if brief.get("initial_user_goal"):
        lines.append(f"- Session Initial Goal: {brief['initial_user_goal']}")
    if brief.get("active_user_goal"):
        lines.append(f"- Active User Goal: {brief['active_user_goal']}")
    if brief.get("last_assistant_summary"):
        lines.append(f"- Latest Peer Summary: {brief['last_assistant_summary']}")

    recent_files = brief.get("recently_touched_files") or []
    if recent_files:
        lines.append(f"- Files Recently Modified by Peer: {', '.join(recent_files[:10])}")

    git_st = brief.get("git_state") or {}
    if git_st.get("is_git_repo"):
        g_hdr = f"{git_st.get('git_branch') or 'HEAD'}@{git_st.get('git_sha') or ''}".rstrip("@")
        dirty_n = int(git_st.get("dirty_count") or 0)
        dirty_preview = ", ".join((git_st.get("dirty_files") or [])[:10])
        if dirty_n > 0:
            lines.append(
                f"- Live Workspace Git State ({g_hdr}, {dirty_n} uncommitted path(s)): {dirty_preview}"
                + (f" (+{dirty_n - 10} more)" if dirty_n > 10 else "")
            )
        else:
            lines.append(f"- Live Workspace Git State ({g_hdr}): clean working tree")

    completed = brief.get("completed_tasks") or []
    if completed:
        lines.append("- Completed Checklist Items: " + " | ".join(completed[:5]))
    pending = brief.get("pending_tasks") or []
    if pending:
        lines.append("- Remaining / Pending Items: " + " | ".join(pending[:6]))

    lines.append("</task_continuity_capsule>")
    return "\n".join(lines)
