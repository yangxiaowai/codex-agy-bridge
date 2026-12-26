# Security Policy

## Security Architecture & Threat Model

`codex-agy-bridge` is a **local-first, zero-cloud** developer tool. Because it bridges conversation transcripts, shell summaries, and execution triggers across AI coding assistants and machines, security is enforced at five layers:

1. **Loopback Isolation & Authentication**
   - In `standalone` and `spoke` modes, `bridge-daemon` binds exclusively to `127.0.0.1`, enforces strict `Host` header validation (mitigating DNS rebinding), and requires a 192-bit random Bearer token stored at `~/.codex-agy-bridge/runtime.json` with mode `0600`.
   - In `hub` mode, only `/api/sync/*` endpoints are reachable from peer machines using the shared 192-bit `sync_token` (`~/.codex-agy-bridge/remote.json`, mode `0600`). Local UI and local control routes remain restricted to loopback clients.
   - **Recommended remote exposure**: Bind Hub to `127.0.0.1` and connect via `codex-agy-bridge remote tunnel <ssh-host>`, or bind over a private mesh VPN (Tailscale / WireGuard). Never expose the Hub port directly to the public internet without TLS and authentication.
2. **Cross-Model Indirect Prompt Injection Mitigation (Peer Framing)**
   - Synchronized peer transcripts and tool outputs are wrapped inside `<peer_history_data>` data fences with tag and code-fence escaping, paired with explicit always-on read-only framing rules in `rules/AGENTS.md`.
3. **Secret Redaction**
   - Obvious credentials (`sk-*`, `AIza*`, `ghp_*`, `github_pat_*`, CSRF headers, Bearer tokens) are redacted before persistence into `bridge.sqlite` or cross-device sync envelopes.
4. **Non-Destructive Native Storage**
   - Native Codex and Antigravity SQLite databases are opened strictly read-only (`mode=ro`). The installer never edits Antigravity's `~/.gemini/config/config.json` and creates timestamped backups before updating `~/.codex/hooks.json` or `~/.codex/config.toml`.
5. **XSS-Safe Console UI**
   - The bundled `ui/app.html` console constructs all transcript and provenance nodes exclusively via DOM `createElement` + `textContent` (zero untrusted `innerHTML`) and operates under Antigravity's `default-src 'none'` Content Security Policy.

## Supported Versions

| Version | Supported |
| :--- | :--- |
| `0.1.x` | Yes |

## Reporting a Vulnerability

If you discover a security issue (for example, auth bypass, prompt-injection escape, lock-bypass race, or unintended credential exposure):

1. **Do not** open a public issue with exploit details.
2. Use GitHub's **Security Advisories ("Report a vulnerability")** tab on this repository, or contact the maintainer privately.
3. Include reproduction steps, OS/runtime versions, and impacted files. We aim to acknowledge reports within 48 hours.
