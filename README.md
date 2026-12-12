<div align="center">

# Claude I/O Meter

**A self-hosted dashboard for the tokens going in and out of your Claude Code sessions,
plus the context window and the 5-hour and 7-day limits on Pro and Max plans.**

One small Python server with no dependencies. It handles several accounts,
stores everything in a local SQLite file, and installs on Windows with one line.

![License: MIT](https://img.shields.io/badge/license-MIT-89b4fa?style=flat-square)
![Python 3.9+](https://img.shields.io/badge/python-3.9%2B-a6e3a1?style=flat-square)
![Dependencies: none](https://img.shields.io/badge/dependencies-none-f9e2af?style=flat-square)
![Windows · macOS · Linux](https://img.shields.io/badge/platform-windows%20%7C%20macos%20%7C%20linux-cba6f7?style=flat-square)

<img src="docs/dashboard.png" alt="Dashboard with two accounts: per-account rate limits, token tiles, hourly chart, sessions and models" width="900">

</div>

---

## Contents

- [What you get](#what-you-get)
- [Install on Windows](#install-on-windows)
- [Uninstall](#uninstall)
- [Multiple accounts](#multiple-accounts)
- [macOS, Linux and Docker](#macos-linux-and-docker)
- [How it works](#how-it-works)
- [Staying inside Anthropic's terms](#staying-inside-anthropics-terms)
- [Configuration](#configuration)
- [HTTP API](#http-api)
- [Troubleshooting](#troubleshooting)
- [Development](#development)

## What you get

- **Token counts for every request**: input, output, cache reads and cache writes, by
  session, model and account, charted hourly or daily.
- **Your plan limits at a glance**: 5-hour and 7-day usage with reset countdowns, as
  meters on the dashboard and in Claude Code's status line:
  ```
  [work] Opus │ ctx 34% │ 5h 23% ↻2h10m │ 7d 41% ↻3d11h │ last ↑1.2k+48.0kc ↓850
  ```
- **Context window fill** for each live session.
- **Several accounts on one server**: personal and work profiles, or teammates. Each
  account can get its own token, and that token can only see its own data.
- **Self-hosted and private**: SQLite on your own machine. No prompts, code or file
  paths are ever stored.
- **No dependencies**: Python standard library only. On Windows, the installer
  brings its own Python.

## Install on Windows

Open PowerShell (no admin rights needed) and run:

```powershell
irm https://raw.githubusercontent.com/gubapi/claude-io-meter/main/install/install.ps1 | iex
```

Then start a new Claude Code session. The meter shows up in the status line, and the
dashboard is in the Start menu as **Claude IO Meter**.

<details>
<summary><b>What the installer does</b></summary>

Everything stays inside your user profile:

| | |
|---|---|
| App + private Python 3.13 (embeddable, SHA-256 verified) | `%LOCALAPPDATA%\Programs\claude-io-meter` |
| Database, tokens, log | `...\claude-io-meter\data` |
| Starts at sign-in | `HKCU\...\Run\ClaudeIoMeter` (shows under Task Manager → Startup apps) |
| Claude Code wiring | `statusLine` and OpenTelemetry `env` in `~\.claude\settings.json`. The original is backed up as `settings.json.before-io-meter` |
| Dashboard shortcut | Start menu → *Claude IO Meter* |
| Uninstall entry | Settings → Apps → Installed apps |

If Claude Code already sends telemetry somewhere else (a company collector, say), the
installer leaves that alone and wires only the status line.

Run the same line again to upgrade. Your data and tokens are kept.
</details>

<details>
<summary><b>Installer options</b></summary>

`irm | iex` can't pass parameters, so every option also reads an environment variable:

```powershell
$env:IOMETER_PORT = '8899'; irm https://raw.githubusercontent.com/gubapi/claude-io-meter/main/install/install.ps1 | iex
```

Or invoke the script as a script block to use normal parameters:

```powershell
& ([scriptblock]::Create((irm https://raw.githubusercontent.com/gubapi/claude-io-meter/main/install/install.ps1))) -Port 8899
```

| Parameter | Env variable | Default | |
|---|---|---|---|
| `-Account` | `IOMETER_ACCOUNT` | none | label this Claude Code profile (gets its own token) |
| `-ClaudeConfigDir` | `IOMETER_CLAUDE_DIR` | `$env:CLAUDE_CONFIG_DIR` or `~\.claude` | which Claude Code profile to wire |
| `-Port` | `IOMETER_PORT` | `8787` | local port |
| `-Ref` | `IOMETER_REF` | `main` | branch or tag to install |
| `-NoTelemetryConfig` | `IOMETER_NO_TELEMETRY=1` | off | status line only |
| `-SkipClaudeConfig` | `IOMETER_SKIP_CLAUDE=1` | off | don't touch Claude Code settings at all |
| `-SourceDir` | `IOMETER_SOURCE` | none | install from a local checkout |
</details>

## Uninstall

Go to **Settings → Apps → Installed apps → Claude I/O Meter → Uninstall**.

The uninstaller stops the server, removes the autostart entry and the shortcut, and
takes its settings back out of every Claude Code profile it wired. Your previous
status line and any env values it replaced are restored. It asks whether to keep your
usage history for a future reinstall.

Scripted removal:

```powershell
& "$env:LOCALAPPDATA\Programs\claude-io-meter\uninstall.ps1" -Quiet -PurgeData
```

## Multiple accounts

Claude Code keeps each login in its own config folder, chosen with `CLAUDE_CONFIG_DIR`.
Wire each profile once, giving each one a label:

```powershell
# your default profile (~\.claude)
& ([scriptblock]::Create((irm https://raw.githubusercontent.com/gubapi/claude-io-meter/main/install/install.ps1))) -Account personal

# a second profile, e.g. one you launch with  $env:CLAUDE_CONFIG_DIR="$HOME\.claude-work"; claude
& ([scriptblock]::Create((irm https://raw.githubusercontent.com/gubapi/claude-io-meter/main/install/install.ps1))) -Account work -ClaudeConfigDir "$HOME\.claude-work"
```

Each labelled profile gets its own token. The server files everything from that token
under that account, whatever the data itself claims. The dashboard then shows:

- an account picker, plus per-account limit meters on the overview
- a *By account* table, with session rows tagged by account

**How data gets assigned to an account** (first match wins):

1. the account bound to the token that sent it
2. an explicit label: `--account` / `IOMETER_ACCOUNT` on the status line, or
   `OTEL_RESOURCE_ATTRIBUTES=iometer.account=<name>` for telemetry
3. the identity Claude Code puts on its telemetry (`user.email`, `user.account_uuid`),
   which you can rename through `aliases`
4. whatever is already known for that session
5. `default`

If a label shows up after a session already has data, that session's history moves
under the label.

**Sharing a server with other people:** give each person an account token from
[`examples/accounts.example.json`](examples/accounts.example.json). A token bound to an
account can only send data to that account and only read that account. The admin token
sees everything. The server re-reads the file when it changes.

> **Note:** Team, Enterprise and API seats don't report 5-hour or 7-day limits to the
> status line, so their limit meters stay empty. Their token counts work normally.

## macOS, Linux and Docker

```bash
git clone https://github.com/gubapi/claude-io-meter && cd claude-io-meter
python3 app/server.py                # http://127.0.0.1:8787
python3 tools/fake_feed.py --multi   # optional: demo data
```

Then merge [`examples/settings.example.json`](examples/settings.example.json) into
`~/.claude/settings.json` and point the `statusLine` command at `app/statusline.py`.

Docker, for a NAS or home server:

```bash
docker build -t claude-io-meter .
docker run -d --name io-meter -p 8787:8787 -e IOMETER_TOKEN=change-me \
  -v io-meter-data:/data --restart unless-stopped claude-io-meter
```

Open `http://<host>:8787/#token=<IOMETER_TOKEN>`. Put a TLS reverse proxy in front if
the traffic leaves your LAN.

## How it works

```mermaid
flowchart LR
    subgraph cc["Claude Code (each profile)"]
        otel["OpenTelemetry events<br/>claude_code.api_request"]
        sl["Status line JSON<br/>context %, 5h / 7d limits"]
    end
    sl --> py["statusline.py<br/>renders meter, trims payload"]
    otel -- "POST /v1/logs<br/>(OTLP http/json)" --> srv
    py -- "POST /ingest/statusline" --> srv
    srv["server.py<br/>accounts · SQLite"] --> ui["Dashboard<br/>GET /"]
```

| Feed | What it gives | Granularity |
|---|---|---|
| **OpenTelemetry events**: Claude Code's built-in [monitoring](https://code.claude.com/docs/en/monitoring-usage) | input, output and cache tokens, model, duration and estimated cost for every API request, subagents included | per request |
| **Status line**: Claude Code's [status line](https://code.claude.com/docs/en/statusline) JSON | context window %, `rate_limits.five_hour` / `seven_day`, session name | per redraw |

## Staying inside Anthropic's terms

Subscription plans (Pro, Max) may not be accessed by bots or scripts, and their sign-in
tokens may not be reused outside Anthropic's own apps. This project stays clear of
both:

- It **never contacts claude.ai or the Anthropic API**. Data flows from Claude Code to
  your server, never the other way.
- It **never reads your Claude credentials or OAuth token**.
- It only uses the two feeds Claude Code documents for this purpose: telemetry export
  and the status line.
- **Prompt and response text never reach it.** Claude Code redacts them from
  telemetry by default, the server keeps only token counts, and the status line script
  forwards a folder name, not paths.

The claude.ai web and mobile apps have no equivalent feed, so this project doesn't
cover them.

## Configuration

| Variable / flag | Default | |
|---|---|---|
| `IOMETER_HOST` / `--host` | `127.0.0.1` | bind address |
| `IOMETER_PORT` / `--port` | `8787` | |
| `IOMETER_DB` / `--db` | `app/iometer.db` | SQLite file |
| `IOMETER_TOKEN` | none | admin token. With no token at all, the server is open, which is fine on 127.0.0.1 |
| `IOMETER_ACCOUNTS` / `--accounts` | `app/accounts.json` | per-account tokens and aliases ([example](examples/accounts.example.json)) |
| `IOMETER_RETENTION_DAYS` | `90` | older rows are pruned hourly |
| `IOMETER_LOG` / `--log` | none | append output to a file, rotated at 5 MB |
| `-v` | off | log every request |

The status line script reads `--account`, `--url`, `--config <json>`, or the
`IOMETER_ACCOUNT`, `IOMETER_URL`, `IOMETER_TOKEN` and `IOMETER_CONFIG` environment
variables. If the server is down, the status line still draws.

## HTTP API

| | |
|---|---|
| `POST /v1/logs` | OTLP/HTTP **JSON** logs. Protobuf gets a 415 response, so set `OTEL_EXPORTER_OTLP_LOGS_PROTOCOL=http/json` |
| `POST /v1/metrics` | accepted and ignored |
| `POST /ingest/statusline` | status line snapshot |
| `GET /api/summary?hours=24&tz=-300&account=work` | totals, time series, per-model, per-session and per-account rollups, plus limits. `tz` is the viewer's UTC offset in minutes |
| `GET /api/sessions/<id>` | requests in one session |
| `GET /healthz` | liveness |

Once any token exists, the ingest endpoints and everything under `/api` need
`Authorization: Bearer <token>`. The dashboard page itself and `/healthz` are always open.

## Troubleshooting

**The status line works but there are no per-request numbers.** Check that telemetry
is arriving: run the server with `-v` (on Windows, see `data\server.log`), send a
prompt, and look for `otlp: +N api_request`. If nothing shows up, run Claude Code once
with `OTEL_LOGS_EXPORTER=console` to confirm it emits events on your plan.

**The limit meters are empty.** They come from the status line, and only on Pro and
Max. They update while Claude Code is running. Add `"refreshInterval": 60` to
`statusLine` if you want samples while it sits idle.

**"Unauthorized" on the dashboard.** Open it through the Start menu shortcut, or add
`#token=<admin token>`. On Windows, the token is in `data\accounts.json`.

**Port in use.** Re-run the installer with `-Port 8899`. It moves the server and points
every profile it has wired at the new port.

**Cost looks high for a Pro plan.** It's Claude Code's API list-price estimate, so it
shows what the same usage would cost on the API. Subscriptions aren't billed per token.

## Development

```bash
python3 -m unittest discover -s tests -v    # end-to-end tests against a real server
python3 app/server.py -v &                  # run locally
python3 tools/fake_feed.py --multi          # two simulated accounts
```

```
app/        server.py · statusline.py · dashboard.html · VERSION
install/    install.ps1 · uninstall.ps1   (Windows, per-user)
tools/      fake_feed.py                  (simulated Claude Code data)
tests/      test_server.py
examples/   settings.example.json · accounts.example.json
```

## License

[MIT](LICENSE). Not affiliated with or endorsed by Anthropic. "Claude" is a trademark of Anthropic, PBC.
