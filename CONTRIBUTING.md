# Contributing to `codex-agy-bridge`

Thank you for your interest in contributing! We welcome bug reports, feature proposals, adapter improvements, UI enhancements, and documentation updates.

## Development Principles

- **Zero runtime Python dependencies**: Everything under `src/codex_agy_bridge/` must run on stock **Python 3.9+** standard library (`/usr/bin/python3`) with zero `pip install` required for end users.
- **Read-only native databases**: Never write directly to Antigravity `conversations/*.db` or Codex `state_5.sqlite` / `thread_history_1.sqlite`. Use official protocol/CLI surfaces only.
- **No silent config clobbering**: Any change touching `~/.codex/` must preserve unrelated user entries and create backups. Never programmatically edit `~/.gemini/config/config.json`.
- **Safe DOM rendering**: In `ui-src/`, never pass transcript or session strings into `innerHTML`.

## Local Setup

```bash
git clone https://github.com/yangxiaowai/codex-agy-bridge.git
cd codex-agy-bridge

# Run the full Python unit & integration test suite (no external apps required)
python3 -m unittest discover -s tests -v

# Link into your local Antigravity plugins directory for live testing
./bin/codex-agy-bridge install --dev
./bin/codex-agy-bridge doctor
```

## Working on the Console UI (`ui-src/`)

Node.js (v20+) is only needed when editing the frontend; the compiled single-file bundle `ui/app.html` is committed so end users never need Node.

```bash
cd ui-src
npm install
npx tsc --noEmit
npm run build   # outputs self-contained ../ui/app.html
```

## Pull Request Checklist

- [ ] All tests pass (`python3 -m unittest discover -s tests -v`)
- [ ] New behavior includes unit/integration tests in `tests/`
- [ ] If `ui-src/` changed, `npx tsc --noEmit && npm run build` ran cleanly and `ui/app.html` is updated
- [ ] If wire formats or lock rules changed, `docs/PROTOCOL.md` and `README.md` / `docs/README_ZH.md` are updated
- [ ] No real personal paths, tokens, or local transcripts are committed
