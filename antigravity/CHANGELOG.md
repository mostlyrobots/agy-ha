# Changelog

## 1.2.4

- **Home Assistant Configuration Labels (`translations/en.yaml`)**: Added clear names and descriptions directly on the add-on Configuration page explaining `ui_mode: "hub"` browser sign-in, `/_signin/`, and `tui` fallback.
- **Native Browser Copy in `tmux`**: Disabled `tmux` mouse capture (`set -g mouse off`) and enabled `set -s set-clipboard on` so normal mouse drag selection and `Ctrl+C` / `Cmd+C` work inside the TUI without holding `Shift`.
- **Paste-Callback Helper (`POST /_signin/callback`)**: Added a validated localhost-only `/auth/callback` forwarder on `/_signin/` so anyone who lands on `http://localhost:<port>/auth/callback?...` can paste the URL directly instead of running `curl` in `2:bash`.

## 1.2.3

- **Clipboard & Popup Fallbacks for HA Ingress**: Added a `navigator.clipboard.writeText()` shim (with `execCommand("copy")` and selectable `<input>` + clickable `Open in New Tab` overlay fallback) and a popup-blocked `window.open()` fallback directly inside the native `agy --hub` Web UI. Improved the `/_signin/` fallback page to use a click-to-select read-only URL input with proper copy error styling.
- **Improved Auth Status & Token Checks**: Added `GET /_signin/status` combining `GetLoginSession` from `agy --hub` with non-secret token metadata checks, replaced the bare `[ -s ]` check in `run.sh` with `has_usable_oauth_token()`, and switched the exit-code-3 wait loop to track `mtime:size`.

## 1.2.2

- **Pure-Browser Google Sign-In**: Google login now automatically switches to copy-paste auth-code mode in the browser (no terminal or `ui_mode: tui` required), replacing the v1.2.1 terminal-redirect gate.
- **Standalone `/_signin/` Copy-Link Page**: Added a `/_signin/` fallback page that fetches the Google sign-in link, provides a one-click copy button and clickable link, and submits the pasted authorization code directly to the hub.

## 1.2.1

- **COOP Header Fix for OAuth Popups**: Rewrites `Cross-Origin-Opener-Policy: same-origin` responses from the upstream hub to `same-origin-allow-popups` so `window.open()` popups are no longer severed inside the Home Assistant Ingress iframe.
- **First-Run Sign-In Gate with Pop-Out Terminal**: Automatically serves a dark-themed sign-in page on `/` and `/index.html` when `/data/.gemini/antigravity-cli/antigravity-oauth-token` is missing or empty, providing a `target="_blank"` button to open `/_terminal/` in a new tab and auto-refreshing to the Web UI once signed in (with `./?skip_auth_gate=1` to bypass).

## 1.2.0

- **Native Antigravity Web UI (`agy --hub`)**: Added `ingress_proxy.py` (`aiohttp`) to serve `agy --hub` behind Home Assistant Ingress by default (`ui_mode: "hub"`), handling `Host`/`Origin` rewriting, automatic bootstrap-to-session CSRF token exchange, Ingress path prefixing, streaming HTTP/RPC, and bidirectional WebSocket proxying.
- **Configurable `ui_mode` & `/_terminal/` Escape Hatch**: Added `ui_mode` option (`"hub"` default, `"tui"` fallback) and kept the persistent `tmux` + `ttyd` terminal running on localhost at `/_terminal/` in `hub` mode.
- **Redacted Hub Supervision**: Added `hub_supervisor_loop` to manage `agy --hub` without `--dangerously-skip-permissions`, atomically persist the bootstrap token to `/tmp/agy-hub-token`, and redact `#t=<token>` values from `/data/hub.log`.

## 1.1.1

- **Remote Control Instance Prefix (`homeassistant-`)**: Sets the container hostname to `homeassistant` and configures `userSettings.cliRemoteControlHostname` / `remoteControlHostname` in `/data/.gemini/config/config.json` so the instance registers as `homeassistant-<word1>-<word2>` (e.g., `homeassistant-glowing-flare`) instead of the internal Supervisor slug `c1c196f8-antigravity-...`.

## 1.1.0

- **Persistent TUI via `tmux`**: Opening the Antigravity sidebar now attaches directly to a persistent `tmux` session running `agy` in `/config`, with a second `2:bash` window accessible via click or `Alt+2`.
- **Lean Multi-Arch Container & Pre-built GHCR Images**: Replaced heavy Debian daemon packages with fast, multi-arch static binaries (`ha` CLI, `docker` CLI, `ttyd`, `uv` / `uvx`) plus `ripgrep`, `fd`, `gh`, `sqlite3`, and `mosquitto-clients`.
- **Home Assistant Context (`GEMINI.md`)**: Pre-seeds `~/.gemini/config/GEMINI.md` so `agy` natively understands `/config`, `ha` CLI commands, `$SUPERVISOR_TOKEN`, and Docker access.
- **Non-Destructive Settings Management**: Enforces Always-Turbo permissions without overwriting model or GCP project choices made inside the `agy` TUI.
- **Persistent `/data/bin/agy` Cache**: Caches the SHA-512 verified `agy` binary in `/data/bin/agy` across container updates.

## 1.0.1

- Fix startup `s6-overlay` PID 1 conflict by setting `init: false`.

## 1.0.0

- Initial release of the Google Antigravity CLI Home Assistant Add-on.
