# Home Assistant Add-on: Google Antigravity CLI

Run the official **Google Antigravity (`agy`)** AI coding assistant and its `remote-control` daemon directly inside Home Assistant OS with the native Web UI (`agy --hub`), an optional/fallback persistent sidebar TUI, pre-installed Home Assistant & Docker toolchain, and **Always-Turbo** permissions.

## Features

- **Native Antigravity Web UI (`ui_mode: "hub"`, default)**: Click **Antigravity** in the Home Assistant sidebar to open the native `agy --hub` Web UI served through a lightweight local Ingress reverse proxy (`/ingress_proxy.py`). No manual token entry is required; the proxy exchanges the local bootstrap token automatically and keeps logs redacted in `/data/hub.log`.
- **Fallback & Escape-Hatch Terminal (`/_terminal/` & `ui_mode: "tui"`)**: In default `hub` mode, the persistent `tmux` + `ttyd` terminal remains available on localhost at `/_terminal/` under your Ingress URL. Set `ui_mode: "tui"` in add-on options to make the persistent terminal the primary sidebar UI directly.
- **Persistent Sidebar TUI (`tmux` + `ttyd`)**: Switch browser tabs or reload Home Assistant without losing your active terminal session, and switch between `1:agy` and `2:bash` by clicking the bottom status bar or pressing `Alt+1` / `Alt+2`.
- **Always-Turbo Mode**: Automatically configures both global (`~/.gemini/antigravity-cli/settings.json`, `/etc/antigravity/admin_settings.json`, `/data/.gemini/config/config.json`) permissions to `turbo` (`always-proceed`), while preserving your selected model and GCP project settings. (`agy --hub` runs without `--dangerously-skip-permissions`, which the hub subcommand rejects.)
- **Automatic `remote-control` Daemon**: Once you complete Google OAuth sign-in, the background supervisor automatically launches and monitors `agy remote-control serve` so your Home Assistant instance appears in [Antigravity Remote Control](https://antigravity.google.com).
- **Purpose-Built Home Assistant Toolchain**:
  - Official Home Assistant CLI (`ha`) with pre-injected `$SUPERVISOR_TOKEN`
  - Docker CLI (`docker`) connected to the host Supervisor Docker socket
  - `git`, `gh` (GitHub CLI), `python3`, `uv` / `uvx`, `ripgrep` (`rg`), `fd`, `jq`, `sqlite3`, `mosquitto-clients`
  - Pre-seeded `~/.gemini/config/GEMINI.md` teaching `agy` how to inspect and manage Home Assistant safely.
- **Automatic Self-Updating Binary**: Dynamically fetches the latest `agy` release for `amd64` or `aarch64` from Google's official updater manifest on startup, verifies its SHA-512 checksum, and caches it in persistent `/data/bin/agy`.

## First-Time Google OAuth Sign-In

For headless Google OAuth sign-in inside Home Assistant OS, temporarily switch `ui_mode` to `"tui"` (or open the fallback terminal at `/_terminal/` appended to your Ingress URL) to complete the interactive login flow inside `agy`. Once authenticated, credentials persist in `/data/.gemini` and both the native Web UI (`ui_mode: "hub"`) and `agy remote-control serve` work automatically.

## Configuration Options

| Option | Default | Description |
| :--- | :--- | :--- |
| `instance_name` | `"homeassistant"` | Instance name displayed in Antigravity Remote Control (`https://antigravity.google.com`). |
| `auto_start_remote_control` | `true` | Automatically start and supervise `agy remote-control serve` once authenticated. |
| `ui_mode` | `"hub"` | Sidebar Ingress UI mode: `"hub"` for the native Antigravity Web UI (with fallback terminal at `/_terminal/`), or `"tui"` for the persistent `tmux` + `ttyd` terminal directly. |
| `git_user_name` | `""` | Optional Git `user.name` configured globally inside the add-on. |
| `git_user_email` | `""` | Optional Git `user.email` configured globally inside the add-on. |
