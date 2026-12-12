# Changelog

Installs update to the newest release listed here (see [Automatic updates](README.md#automatic-updates)).
Each section becomes that release's notes on GitHub.

## v0.4.0 — 2026-12-12

The first release. Install on Windows with one line:

```powershell
irm https://github.com/gubapi/claude-io-meter/releases/latest/download/install.ps1 | iex
```

**Token meter**
- Input, output, cache-read and cache-write tokens for every Claude Code request, by
  session, model and account, charted hourly or daily.
- The 5-hour and 7-day limits on Pro and Max plans, with reset countdowns, plus context
  window fill for each session.
- A status line inside Claude Code:
  `[work] Opus │ ctx 34% │ 5h 23% ↻2h10m │ 7d 41% ↻3d11h │ last ↑1.2k+48.0kc ↓850`
- Uses only Claude Code's own telemetry export and status line feed. It never contacts
  claude.ai or the Anthropic API, and never reads your credentials.

**Accounts**
- Add accounts from the dashboard with no restart. On the same computer one click sets
  up a separate Claude Code profile and a `claude-<name>` command. For another computer
  you get a one-line command (Windows, macOS or Linux) that works for 15 minutes.
- Each account has its own key, and that key can only see its own data. Sign-ins that
  Claude Code reports (email or account ID) can be named, and their history moves with
  them.

**Windows install**
- Per-user, no admin rights. Ships its own checksum-verified Python 3.13, starts at
  sign-in, and adds a Start menu shortcut to the dashboard.
- Uninstall from Settings → Apps. It restores your previous Claude Code status line
  and settings, and asks whether to keep your history.

**Automatic updates**
- Follows this repo's GitHub Releases: weekly (the default), hourly, or off. Change it
  in the dashboard under **Updates**.
- Each release is downloaded and tested before it replaces anything, and an install
  never moves to an older version. Computers connected to your server follow its
  version.

**Under the hood**
- Python standard library only, with SQLite storage. Runs on Windows, macOS, Linux
  and in Docker.
- Tested on every push on all three systems, plus a real install → upgrade →
  uninstall on Windows.
