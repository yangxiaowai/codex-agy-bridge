"""Codex <-> Antigravity Session Bridge.

A zero-dependency federated session bridge connecting OpenAI Codex and Google
Antigravity with shared conversation history, SSH-style exclusive write leases,
incremental delta synchronization, origin badges, and a dual-mode console UI.
"""

from __future__ import annotations

__version__ = "0.1.0"
APP_NAME = "codex-agy-bridge"
APP_ANTIGRAVITY = "antigravity"
APP_CODEX = "codex"
VALID_APPS = (APP_ANTIGRAVITY, APP_CODEX)
