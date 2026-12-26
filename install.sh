#!/bin/sh
# One-line installer for codex-agy-bridge (macOS / Linux)
# Inspect before running: https://github.com/yangxiaowai/codex-agy-bridge/blob/main/install.sh
set -eu

REPO_URL="${CODEX_AGY_BRIDGE_REPO:-https://github.com/yangxiaowai/codex-agy-bridge.git}"
REF="${CODEX_AGY_BRIDGE_REF:-main}"
INSTALL_DIR="${CODEX_AGY_BRIDGE_INSTALL_DIR:-$HOME/.local/share/codex-agy-bridge}"
BIN_DIR="${CODEX_AGY_BRIDGE_BIN_DIR:-$HOME/.local/bin}"

if ! command -v python3 >/dev/null 2>&1; then
  echo "Error: python3 (>= 3.9) is required." >&2
  exit 1
fi

if ! command -v git >/dev/null 2>&1; then
  echo "Error: git is required to clone codex-agy-bridge." >&2
  exit 1
fi

mkdir -p "$(dirname "$INSTALL_DIR")" "$BIN_DIR"

if [ -d "$INSTALL_DIR/.git" ]; then
  echo "Updating existing installation at $INSTALL_DIR..."
  git -C "$INSTALL_DIR" fetch --depth 1 origin "$REF"
  git -C "$INSTALL_DIR" checkout -q FETCH_HEAD
else
  echo "Cloning codex-agy-bridge ($REF) into $INSTALL_DIR..."
  git clone --depth 1 --branch "$REF" "$REPO_URL" "$INSTALL_DIR"
fi

chmod +x "$INSTALL_DIR"/bin/*
ln -sf "$INSTALL_DIR/bin/codex-agy-bridge" "$BIN_DIR/codex-agy-bridge"

echo "Registering Antigravity plugin & Codex hooks/MCP..."
"$INSTALL_DIR/bin/codex-agy-bridge" install --dev

echo ""
echo "codex-agy-bridge installed!"
echo "  CLI: $BIN_DIR/codex-agy-bridge"
echo "  Run diagnostics: codex-agy-bridge doctor"
echo ""
echo "Next steps:"
echo "  1. Antigravity App: Open Plugins -> Installed and ensure 'Codex ⇄ Antigravity Session Bridge' is enabled."
echo "  2. Codex Desktop/CLI: Approve the one-time 'Hooks need review' prompt on next launch."
echo "  3. Multi-device (MBP <-> Mac mini): Run 'codex-agy-bridge remote init-hub' on your Hub Mac."
