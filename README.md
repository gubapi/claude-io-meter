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
[![Latest release](https://img.shields.io/github/v/release/gubapi/claude-io-meter?style=flat-square&color=fab387&label=release)](https://github.com/gubapi/claude-io-meter/releases/latest)
[![CI](https://img.shields.io/github/actions/workflow/status/gubapi/claude-io-meter/ci.yml?branch=main&style=flat-square&label=tests)](https://github.com/gubapi/claude-io-meter/actions/workflows/ci.yml)

<img src="docs/dashboard.png" alt="Dashboard with three accounts: a health warning, per-account limits with a pace warning, token tiles, hourly chart, most expensive prompts and alerts" width="900">

</div>

---

## Contents

- [What you get](#what-you-get)
- [Install on Windows](#install-on-windows)
- [Uninstall](#uninstall)
- [Multiple accounts](#multiple-accounts)
- [Limits from the desktop app and VS Code](#limits-from-the-desktop-app-and-vs-code)
- [Alerts and forecasts](#alerts-and-forecasts)
- [Finding what costs the most](#finding-what-costs-the-most)
- [Settings, backups and export](#settings-backups-and-export)
- [On your phone](#on-your-phone)
- [Automatic updates](#automatic-updates)
- [macOS, Linux and Docker](#macos-linux-and-docker)
- [How it works](#how-it-works)
- [Staying inside Anthropic's terms](#staying-inside-anthropics-terms)
- [Configuration](#configuration)
- [HTTP API](#http-api)
- [Troubleshooting](#troubleshooting)
- [Development](#development)
- [Publishing a release](#publishing-a-release)
- [Changelog](CHANGELOG.md)

## What you get

- **Token counts for every request**: input, output, cache reads and cache writes, by
  session, model and account, charted hourly or daily.
- **Your plan limits at a glance**: 5-hour and 7-day usage with reset countdowns, as
  meters on the dashboard and in Claude Code's status line:
  ```
  [work] Opus │ ctx 34% │ 5h 23% ↻2h10m │ 7d 41% ↻3d11h │ last ↑1.2k+48.0kc ↓850
  ```
  They stay current from the desktop app's Code tab and VS Code too, through a small
  Claude Code mod that setup turns on.
- **Alerts before you hit a limit**: a desktop notification at 80% and 95% (you pick),
  a warning when your current pace reaches the 5-hour limit before it resets, and a
  note when it resets. The forecast shows in the status line too: `5h 72% ⚠35m`.
- **A tray icon** on Windows with your 5-hour usage next to the clock.
- **What costs the most**: your most expensive prompts, how much of each session came
  from cache, and a `/compact` hint when the context window is nearly full.
- **Any date range**, with **CSV export** for spreadsheets.
- **Warnings when data stops arriving**: a profile whose telemetry is missing, or an
  account that went quiet.
- **Context window fill** for each live session.
- **Add accounts from the dashboard**: works immediately, no restart. On the same
  computer one click sets up the Claude Code profile and a `claude-<name>` command.
  Another computer gets a one-line command to paste.
- **Several accounts on one server**: personal and work profiles, or teammates. Each
  account sends with its own key, which can't open the dashboard. A view link shows
  one account's numbers, read-only, to whoever you give it.
- **Updates itself**: installs follow this repo's GitHub Releases, weekly or within an
  hour of a new release. Each release is verified and tested before it replaces
  anything, the previous version stays one click away, and computers connected to your
  server follow its version, getting the files from GitHub, verified.
- **Settings in the dashboard**: alerts, what the status line shows, history length,
  port, and backups you can download and restore.
- **On your phone**: the dashboard installs to your home screen, and works privately
  from anywhere through Tailscale.
- **Self-hosted and private**: SQLite on your own machine. No prompts, code or file
  paths are ever stored.
- **No dependencies**: Python standard library only. On Windows, the installer
  brings its own Python.

## Install on Windows

Open PowerShell (no admin rights needed) and run:

```powershell
irm https://github.com/gubapi/claude-io-meter/releases/latest/download/install.ps1 | iex
```

That downloads the installer from the
[latest release](https://github.com/gubapi/claude-io-meter/releases/latest), and the
installer installs that same release, verified first: the release's `app.zip` must
match the SHA-256 GitHub lists for it, and GitHub must hold a build attestation saying
this project's release workflow built it. If either check fails, or no release can be
found, nothing is installed. Then start a new Claude Code session. The meter
shows up in the status line, and the dashboard is in the Start menu as
**Claude IO Meter**. To add more accounts, use the dashboard's **Accounts** button
([see below](#multiple-accounts)).

<details>
<summary><b>What the installer does</b></summary>

Everything stays inside your user profile:

| | |
|---|---|
| App + private Python 3.13 (embeddable, SHA-256 verified) | `%LOCALAPPDATA%\Programs\claude-io-meter` |
| Database, tokens, log | `...\claude-io-meter\data` |
| Starts at sign-in | `HKCU\...\Run\ClaudeIoMeter` (shows under Task Manager → Startup apps), with the tray icon |
| Claude Code wiring | `statusLine` and OpenTelemetry `env` in `~\.claude\settings.json`. The original is backed up as `settings.json.before-io-meter` |
| Dashboard shortcut | Start menu → *Claude IO Meter* |
| `claude-<account>` commands (if you add accounts) | `...\claude-io-meter\bin`, added to your user PATH |
| Uninstall entry | Settings → Apps → Installed apps |

If Claude Code already sends telemetry somewhere else (a company collector, say), the
installer leaves that alone and wires only the status line.

From then on it [updates itself](#automatic-updates). Running the same line again also
upgrades, and your data and keys are kept.
</details>

<details>
<summary><b>Check the installer before running it</b></summary>

Piping into `iex` runs the script as it arrives, so there's no moment to check it. To
check it first, download it, verify it with the [GitHub CLI](https://cli.github.com),
then run it:

```powershell
irm https://github.com/gubapi/claude-io-meter/releases/latest/download/install.ps1 -OutFile install.ps1
gh attestation verify install.ps1 -R gubapi/claude-io-meter --signer-workflow gubapi/claude-io-meter/.github/workflows/release.yml
powershell -ExecutionPolicy Bypass -File .\install.ps1 -Verify strict
```

`-Verify strict` makes the installer, and later the updater, require the same signature
check for `app.zip`, so they wait if `gh` isn't installed. Without `gh` you can still
compare `Get-FileHash install.ps1` with the SHA-256 listed on the release page.
</details>

<details>
<summary><b>Installer options</b></summary>

`irm | iex` can't pass parameters, so every option also reads an environment variable:

```powershell
$env:IOMETER_PORT = '8899'; irm https://github.com/gubapi/claude-io-meter/releases/latest/download/install.ps1 | iex
```

Or invoke the script as a script block to use normal parameters:

```powershell
& ([scriptblock]::Create((irm https://github.com/gubapi/claude-io-meter/releases/latest/download/install.ps1))) -Port 8899
```

| Parameter | Env variable | Default | |
|---|---|---|---|
| `-Account` | `IOMETER_ACCOUNT` | none | name this Claude Code profile's account (gets its own key) |
| `-ClaudeConfigDir` | `IOMETER_CLAUDE_DIR` | `$env:CLAUDE_CONFIG_DIR` or `~\.claude` | which Claude Code profile to wire |
| `-Port` | `IOMETER_PORT` | `8787` | local port |
| `-Ref` | `IOMETER_REF` | latest release | a release tag (`v0.7.0`, verified), or a branch for an unverified development install |
| `-Verify` | `IOMETER_VERIFY` | `auto` | `auto`: SHA-256 and build attestation, plus the signature when `gh` is installed. `strict`: the signature check is required (needs `gh`). Also sets the updater's policy |
| `-AutoUpdate` | `IOMETER_AUTO_UPDATE` | `weekly` | `release` (hourly check), `weekly` or `off` |
| `-NoTelemetryConfig` | `IOMETER_NO_TELEMETRY=1` | off | no per-request token counts: the status line and the mod still report limits. On a profile that was already connected, it takes the meter's telemetry settings back out and restores what was there before |
| `-SkipClaudeConfig` | `IOMETER_SKIP_CLAUDE=1` | off | don't touch Claude Code settings at all |
| `-NoLauncher` | `IOMETER_NO_LAUNCHER=1` | off | don't create a `claude-<account>` command |
| `-NoMod` | `IOMETER_NO_MOD=1` | off | don't turn on the [mod](#limits-from-the-desktop-app-and-vs-code) for the desktop app and VS Code |
| `-SourceDir` | `IOMETER_SOURCE` | none | install from a local checkout (not verified) |
| `-ServerUrl`, `-Token` | `IOMETER_SERVER`, `IOMETER_CONNECT_TOKEN` | none | connect mode: set up this computer against an existing server (the dashboard writes this command for you) |
</details>

## Uninstall

Go to **Settings → Apps → Installed apps → Claude I/O Meter → Uninstall**.

The uninstaller stops the server and the tray icon, removes the autostart entry, the shortcut and any
`claude-<account>` commands, and takes its settings back out of every Claude Code
profile it set up. Your previous status line and any env values it replaced are restored.
It asks whether to keep your usage history (and its backups) for a future reinstall.

Scripted removal:

```powershell
& "$env:LOCALAPPDATA\Programs\claude-io-meter\uninstall.ps1" -Quiet -PurgeData
```

## Multiple accounts

Open the dashboard and click **Accounts**.

<img src="docs/accounts-panel.png" alt="Accounts panel: add an account, list of accounts, sign-ins waiting for a name" width="560">

**Add an account.** Type a name such as `work` and click **Add account**. It works at
once, with no restart.

- **On this computer**, leave *Set it up on this computer too* checked. The server
  creates a Claude Code profile in `~/.claude-work`, connects it to the meter, and adds
  a `claude-work` command. Open a new terminal, run `claude-work`, type `/login` the
  first time and sign in with that account. Your other profile is untouched.
- **On another computer**, copy the one-line command the dashboard shows and run it
  there. It installs only the status line and the mod (plus a private Python on
  Windows) and connects that computer's Claude Code profile. The command carries only
  the server's address, the account's sending key and the account name: the files come
  from the GitHub release matching your server's version, verified before they're
  used, never from your server. The link works for 15 minutes, and **Set up another
  computer** makes a fresh one.

<img src="docs/accounts-added.png" alt="Account added: ready on this computer, plus commands for other computers" width="560">

**Name a sign-in.** Before you add any accounts, Claude Code's telemetry still says
who is signed in (an email address or account ID). These sign-ins show up under
*Sign-ins seen in your data*. Give one a name and its history moves under that name.

**Share one account's numbers.** *View link* gives a link that opens the dashboard for
that account only. It can't change anything, see other accounts or send data. *Turn
off this link* cuts it off right away.

**Remove an account.** Its keys (and its view link) stop working right away, and its
history stays on the dashboard. If it was set up on this computer, you can undo that
profile's settings too.

<details>
<summary><b>How data is assigned to an account</b></summary>

First match wins:

1. the account bound to the key that sent it
2. an explicit label: `--account` / `IOMETER_ACCOUNT` on the status line, or
   `OTEL_RESOURCE_ATTRIBUTES=iometer.account=<name>` for telemetry
3. the sign-in Claude Code puts on its telemetry (`user.email`, `user.account_uuid`),
   renamed if you've named it
4. whatever is already known for that session
5. `default`

If a label shows up after a session already has data, that session's history moves
under the label. Keys and names live in `accounts.json`; the server re-reads the file
whenever it changes, so editing it by hand works too
([example](examples/accounts.example.json)).
</details>

<details>
<summary><b>What each key can do</b></summary>

| Key | Send data | Dashboard and CSV | Accounts, settings, backups, updates |
|---|---|---|---|
| **Sending key** (`"role": "collector"`), one per profile or account | yes; bound to its account when it has one | no | no |
| **View link** (`"role": "reader"`) | no | its own account only | no |
| **Admin key** (`"role": "admin"`), the Start menu shortcut and tray use it | no | every account | yes |

The installer gives every Claude Code profile a sending key, also when you don't name
an account. A sending key without an account can't write into an account that has a key
of its own. Data it sends is filed by the sign-in Claude Code reports, as before.

**Keys from v0.6.1 and earlier** keep working for now: an admin key without a role can
still send, and an account key without a role still sends and reads its own account.
When the server starts, it moves profiles on its own computer that send with the admin
key to a sending key (the replacement is checked before it's handed out, and settings
you changed by hand are left alone). If data still arrives with the admin key, from
another computer or a Docker client, the dashboard says so: run the setup again on that
computer, or add an account and use its key. A later version will stop taking data sent
with the admin key; the changelog will say when.
</details>

<details>
<summary><b>Without the dashboard</b></summary>

```bash
# any OS, from a checkout: connect a profile to a server with an account key
python3 app/connect.py wire --server http://127.0.0.1:8787 --token <key> --account work --config-dir ~/.claude-work
python3 app/connect.py list
python3 app/connect.py unwire --account work
```

On Windows the installer takes `-Account work -ClaudeConfigDir "$HOME\.claude-work"`.
</details>

> **Note:** Team, Enterprise and API seats don't report 5-hour or 7-day limits to the
> status line, so their limit meters stay empty. Their token counts work normally.

> **Fair use:** tracking several accounts you're entitled to use is fine. Using several
> accounts to get around usage limits is not allowed by Anthropic's usage policy.

## Limits from the desktop app and VS Code

Claude Code reports your plan limits through its status line, which only runs in a
terminal. To get them from Claude Code in the **desktop app's Code tab**, the **VS Code
extension** and **`claude -p`** runs as well, setup turns on a small
[Claude Code mod](https://code.claude.com/docs/en/plugins/mods/overview) named
`io-meter`. After each turn it sends the same figures the status line does: the 5-hour
and 7-day limits, the context window's fill, the session's cost estimate, the model,
and the project's folder name. In a terminal it does nothing, since the status line
already reports there.

- **How it's installed**: the mod lives in the app folder (`app/mod`). Setup lists that
  folder in the profile's `settings.json` (`extraKnownMarketplaces` and
  `enabledPlugins`), and if the `claude` command is installed, it also runs
  `claude plugin install io-meter@claude-io-meter`. After an update, the server adds the
  mod once to profiles connected before it existed. Without the command (a desktop-only
  setup), Claude Code picks the mod up by itself once a session has started, so it's on
  from the session after that. Claude Code loads it straight from the app folder, so it
  updates with the app.
- **Where it sends**: to the server the profile is connected to, found through the
  status line's config file. A profile that isn't connected makes it do nothing.
- **What it can do**: run `claude plugin validate app/mod/io-meter` to see the list.
  It reads settings and one config file, asks Claude Code for the session's figures and
  makes one HTTP request per report. It never sees or sends prompts or replies.
- **Turn it off**: install with `-NoMod` (or `IOMETER_NO_MOD=1`), run
  `connect.py wire ... --no-mod`, or disable it in Claude Code's `/plugin` panel.
- **Organizations**: an administrator can stop mods that users install
  (`allowManagedModsOnly`). The mod then doesn't load, and limits come from the
  terminal only, as before.

Claude in the web, desktop and mobile chat apps still has no feed like this, so
usage there shows up at Claude Code's next report. See
[the troubleshooting note](#troubleshooting).

## Alerts and forecasts

The meter warns you before a limit cuts you off. Each alert shows on the dashboard and,
if you leave it on, as a desktop notification (Windows, macOS, or `notify-send` on
Linux):

| Alert | When |
|---|---|
| **Threshold** | the 5-hour or 7-day limit passes 80% or 95%. Each fires once per window, per account. A jump straight past both sends one alert |
| **Pace** | at the rate you've used the 5-hour window over the last hour, you'd hit 100% within 30 minutes, before it resets |
| **Reset** | a window you were warned about has reset |

The thresholds, the pace warning's lead time and the notifications themselves are under
**Settings → Alerts**, which also has a **Send a test notification** button.

The forecast is on the dashboard (*At this pace you'll hit it in 25m*) and in the
status line, after the 5-hour meter:

```
[work] Opus │ ctx 84% /compact? │ 5h 72% ↻1h20m ⚠35m │ 7d 41% ↻3d4h
```

On Windows a **tray icon** next to the clock shows the fullest 5-hour window as a ring
with its percentage. Hover for each account's numbers, double-click for the dashboard,
right-click for Updates and Settings. It gets a dot when something needs a look. Turn
it off under **Settings → Server**.

## Finding what costs the most

- **Most expensive prompts**: each prompt you typed, with the requests it caused (tool
  calls and subagents included), their tokens and the API-price estimate. Click one to
  open its session. Only the prompt's length is known, never its text.
- **Cached %** for each session: how much of the input came from the prompt cache.
  High is good. Sessions that keep re-reading a very large context, or whose cache keeps
  expiring, get a tip.
- **`/compact?`** appears in the status line once the context window is 80% full.
- **Health warnings** at the top of the dashboard: a profile whose status line reports
  but whose telemetry never arrives (so input and output counts are missing), an account
  key that never sent anything, or one that has been quiet for 3 days (adjustable). Each
  can be dismissed for a week.

## Settings, backups and export

**Settings** in the dashboard header (admin key only):

<img src="docs/settings.png" alt="Settings, Status line tab: checkboxes for each part of the status line and a live preview" width="560">

| Tab | |
|---|---|
| **Alerts** | on/off, thresholds for each window, pace warning, reset notes, desktop notifications, test button |
| **Status line** | which parts it shows (account, model, context, `/compact` hint, limits, pace warning, last request, session cost) and a compact mode for narrow terminals, with a live preview. Every connected computer picks the change up within seconds |
| **Data** | how long history is kept, database size, weekly automatic backups, download, save and restore |
| **Server** | the port (Windows install: the server, its autostart, the Start menu shortcut and the profiles on this computer all move together), the tray icon, the quiet-account warning |
| **Phone** | the steps below |

**Backups** are one zip each: a consistent copy of the database taken while the server
runs, plus your settings and the names you gave sign-ins. **They hold no keys**, so a
downloaded copy can't be used to send data or open the dashboard. Treat them as private
anyway: the history includes project and session names and sign-in emails. A backup is
saved to `data/backups` every week (the last 4 are kept), and you can download one or
save one at any time.

**Restoring**, from that list or from a file, replaces the history and settings and keeps
this computer's keys and accounts. The restore lists accounts in the history that have
no key here, so you know which computers to set up again. Settings only cover what a
backup carries (alerts, status line, data, tray, health); this computer's update policy
and anything a newer version added stay as they are. It's all or nothing: the backup is
checked before anything changes, and if applying it fails, the database, keys and
settings all go back to how they were.

Before every restore, the current state is saved twice: as a backup in `data/backups`
(to undo the restore from the dashboard) and complete, keys included, in
`data/recovery` (owner-only on macOS/Linux; inside your user profile on Windows). The
dashboard never lists or serves `data/recovery`; it's there to copy back by hand.

**Backups from v0.6.1 and earlier** held keys. Restoring one keeps this computer's keys
unless you choose to import the backup's (the dashboard asks after restoring; through
the API, `{"import_keys": true}` or `?import_keys=1`). When the server starts, it moves
such backups out of `data/backups` into `data/recovery/legacy` and leaves a copy without
keys in their place.

**Date range and CSV**: pick **Custom** next to 24h / 7d / 30d for any range of days.
**Export CSV** downloads every request in the current range and account, one row each,
ready for a spreadsheet.

## On your phone

The dashboard is an installable web app. With [Tailscale](https://tailscale.com) it
works from anywhere, and only your own devices can reach it:

1. Install Tailscale on the computer running the meter and on your phone, signed in to
   the same account.
2. On the computer, run once:
   ```
   tailscale serve --bg 8787
   ```
   The first time, Tailscale asks you to turn on HTTPS for your network.
3. On the phone, open the `https://<computer>.<tailnet>.ts.net` address it prints, with
   `/#token=<admin key>` added. **Settings → Phone** shows the exact suffix to copy.
4. iPhone: Share → **Add to Home Screen**. Android: ⋮ → **Install app**.

The phone remembers the key, so the home screen icon opens straight to your numbers.
**Settings → Phone → Forget the key on this device** removes it. Requests that arrive
through Tailscale never count as "this computer", so they can't set up Claude Code
profiles on it.

## Automatic updates

Installs follow this repo's **GitHub Releases**. Only versions published as a release
are installed. Pushes to `main` are not, and an install never moves to an older version.

Choose how often in the dashboard under **Updates**. An orange dot appears there when a
new version is out.

<img src="docs/updates.png" alt="Updates panel: installed version, a newer release with an Update now button, and the automatic update setting" width="520">

| Setting | What happens |
|---|---|
| **Weekly** *(default)* | checks once a week and installs a newer release |
| **As soon as a new release is published** | checks every hour, so a release arrives within about an hour |
| **Off** | only when you click **Check now** → **Update now** |

GitHub can't reach into your computer, so "as soon as published" means a cheap hourly
check. It's one conditional request that GitHub doesn't count against its rate limit
when nothing changed.

Every update is **verified before anything is unpacked**, then **tested before it
replaces anything**:

1. The release's `app.zip` must match the SHA-256 GitHub lists for it.
2. GitHub must hold a build provenance attestation for those exact bytes, saying this
   repository's release workflow built them from `main` or the release tag.
3. With the [GitHub CLI](https://cli.github.com) installed, `gh attestation verify`
   also checks the attestation's signature. **Updates → Verification → Strict**
   (`"updates": {"verify": "strict"}` in `config.json`) requires it, so updates wait
   until `gh` is there.
4. Its version must match its release tag, every file must compile, and the new server
   must start and open a database in a separate process.

If a check fails, nothing changes and the dashboard says why. What was checked is kept
next to the version as `app\RELEASE.json` (**Updates → Verified** shows it), and the
previous version keeps its own. Without `gh`, step 2 trusts GitHub's API over HTTPS,
like the download itself; it catches a swapped or corrupted file and a package nobody
built through the release workflow, and **Strict** covers the rest. Only then is it
installed:

- **Windows:** the new installer runs in update mode. It keeps your data, keys and
  Claude Code settings, refreshes the bundled Python if needed, and restarts the server.
  The log is in `data\update.log`. If anything fails, the previous server is started
  again.
- **Linux/macOS service or plain copy:** the app folder is backed up to `app.previous`,
  the new files are copied in, and the server restarts itself.
- **Git checkouts and Docker** aren't changed in place. The dashboard still tells you
  when there's a new release, and you update with `git pull` or a new image.

**Rolling back.** After an update, the version you had before stays in `app.previous`,
with its verification record, and **Updates → Roll back to …** puts it back and
restarts. The temporary files of an update are removed only once the new version has
started and read the database. Automatic updates then skip
the version you rolled back from until a newer one comes out. **Update now** still
installs it if you ask.

**Updating from v0.6.1 or earlier:** releases from before verified packages have no
`app.zip`, and the update that brings verification is still downloaded by the old
updater (a plain tag archive over HTTPS). Every update after that is verified. To
verify that first one too, run the install line instead of **Update now**.

**Windows installs of v0.4.0 or v0.5.0** can't update themselves: their updater
started the installer in a way Windows PowerShell can quit on, so **Update now** stays
on "Updating". Run the install line once by hand to get v0.5.1 or later. Updates work
from there on.

**Computers connected to your server** (through an Accounts link) follow its version,
but never take code from it. The server only says which version it runs. When that's
newer, the status line starts `connect.py self-update` in a separate process (at most
once every 6 hours, never slowing the status line down), which downloads that release
from GitHub, verifies it like any update, and swaps in the client files all at once,
keeping the previous ones in `app.previous-client`. Then it adds what the new version
wires (such as the mod) to that computer's profiles, leaving out profiles set up with
`--no-mod` and ones that no longer use the meter's status line. If anything fails,
nothing changes and it tries again later. On that computer:

```bash
python3 app/connect.py updates manual    # only show "update x.y.z" in the status line
python3 app/connect.py self-update       # ...and install it when you choose (verified)
python3 app/connect.py updates auto --verify strict   # back to automatic; require gh
```

(On Windows: `& "$env:LOCALAPPDATA\Programs\claude-io-meter\python\python.exe" "$env:LOCALAPPDATA\Programs\claude-io-meter\app\connect.py" ...`.)
Computers set up by v0.6.1 and earlier still copy the status line from the server one
last time (the server keeps `/dist` for that during the transition); that copy brings
the new client, and from then on they update as described here.

## macOS, Linux and Docker

Download a release and run the server:

```bash
mkdir claude-io-meter && cd claude-io-meter
curl -fsSL https://github.com/gubapi/claude-io-meter/archive/refs/tags/v0.6.1.tar.gz | tar xz --strip-components=1
python3 app/server.py                # http://127.0.0.1:8787
python3 tools/fake_feed.py --multi   # optional: demo data
```

Use the newest tag from [Releases](https://github.com/gubapi/claude-io-meter/releases).
A folder unpacked from a release updates itself. A `git clone` works too, but you
update it with `git pull`.

Then connect your Claude Code profile:

```bash
python3 app/connect.py wire --server http://127.0.0.1:8787 --token <key>
```

Leave out `--token` if the server has no keys yet. Or add an account in the dashboard
and run the one-line command it gives you; that works on any computer that can reach
the server. To do it by hand, merge
[`examples/settings.example.json`](examples/settings.example.json) into
`~/.claude/settings.json` instead.

Docker, for a NAS or home server:

```bash
docker build -t claude-io-meter .
docker run -d --name io-meter -p 8787:8787 -e IOMETER_TOKEN=change-me \
  -v io-meter-data:/data --restart unless-stopped claude-io-meter
```

Open `http://<host>:8787/#token=<IOMETER_TOKEN>`. `IOMETER_TOKEN` is an admin key from
before keys had roles, so it can still send data for now; give your computers an
account's sending key instead (Accounts → Add account). Put a TLS reverse proxy in front
if the traffic leaves your LAN.

## How it works

```mermaid
flowchart LR
    subgraph cc["Claude Code (each profile)"]
        otel["OpenTelemetry events<br/>claude_code.api_request"]
        sl["Status line JSON<br/>context %, 5h / 7d limits<br/>(terminal)"]
        mod["io-meter mod<br/>the same figures<br/>(desktop app, VS Code, -p)"]
    end
    sl --> py["statusline.py<br/>renders meter, trims payload"]
    otel -- "POST /v1/logs<br/>(OTLP http/json)" --> srv
    py -- "POST /ingest/statusline" --> srv
    mod -- "POST /ingest/statusline" --> srv
    srv["server.py<br/>accounts · SQLite"] --> ui["Dashboard<br/>GET /"]
```

| Feed | What it gives | Granularity |
|---|---|---|
| **OpenTelemetry events**: Claude Code's built-in [monitoring](https://code.claude.com/docs/en/monitoring-usage) | input, output and cache tokens, model, duration and estimated cost for every API request, subagents included | per request |
| **Status line**: Claude Code's [status line](https://code.claude.com/docs/en/statusline) JSON | context window %, `rate_limits.five_hour` / `seven_day`, session name | per redraw, in a terminal |
| **Mod**: a Claude Code [mod](https://code.claude.com/docs/en/plugins/mods/overview)'s `session.measure` event | the same limits, context fill and cost | after each turn, in the desktop app, VS Code and `-p` |

## Staying inside Anthropic's terms

Subscription plans (Pro, Max) may not be accessed by bots or scripts, and their sign-in
tokens may not be reused outside Anthropic's own apps. This project stays clear of
both:

- It **never contacts claude.ai or the Anthropic API**. Data flows from Claude Code to
  your server, never the other way.
- It **never reads your Claude credentials or OAuth token**.
- It only uses what Claude Code offers for this: telemetry export, the status line,
  and its plugin system for the mod. The mod reads the figures Claude Code hands every
  mod and sends them to your server; it makes no requests of its own to Anthropic.
- **Prompt and response text never reach it.** Claude Code redacts them from
  telemetry by default, the server keeps only token counts, and the status line script
  forwards a folder name, not paths.

Claude in the web, desktop and mobile chat apps has no equivalent feed, so this project
doesn't read those. Their usage still counts toward the limits Claude Code reports.

## Configuration

| Variable / flag | Default | |
|---|---|---|
| `IOMETER_HOST` / `--host` | `127.0.0.1` | bind address |
| `IOMETER_PORT` / `--port` | `8787` | |
| `IOMETER_DB` / `--db` | `app/iometer.db` | SQLite file |
| `IOMETER_TOKEN` | none | admin token. With no token at all, the server is open, which is fine on 127.0.0.1 |
| `IOMETER_ACCOUNTS` / `--accounts` | `app/accounts.json` | per-account tokens and aliases ([example](examples/accounts.example.json)) |
| `IOMETER_DATA_DIR` / `--data-dir` | `data/` next to `app/` | settings (`config.json`), backups, update state, connected profiles, `claude-<account>` launchers |
| `IOMETER_RETENTION_DAYS` | `90` | older rows are pruned hourly. **Settings → Data** overrides it |
| `IOMETER_LOG` / `--log` | none | append output to a file, rotated at 5 MB |
| `IOMETER_CLAUDE` | the `claude` on PATH | which `claude` command setup uses to install the mod, or `none` to never run one |
| `IOMETER_GH` | the `gh` on PATH | which GitHub CLI checks release signatures, or `none` to never use one |
| `IOMETER_UPDATE_API` | `https://api.github.com` | where releases and attestations are looked up (tests point it at `tools/fake_release.py`; plain HTTP only to this computer) |
| `-v` | off | log every request |

The status line script reads `--account`, `--url`, `--config <json>`, or the
`IOMETER_ACCOUNT`, `IOMETER_URL`, `IOMETER_TOKEN` and `IOMETER_CONFIG` environment
variables. If the server is down, the status line still draws, using the last
preferences it received.

Everything under **Settings** lives in `data/config.json`, which you can also edit by
hand while the server is stopped.

## HTTP API

| | |
|---|---|
| `POST /v1/logs` | OTLP/HTTP **JSON** logs. Protobuf gets a 415 response, so set `OTEL_EXPORTER_OTLP_LOGS_PROTOCOL=http/json` |
| `POST /v1/metrics` | accepted and ignored |
| `POST /ingest/statusline` | status line snapshot |
| `GET /api/summary?hours=24&tz=-300&account=work` | totals, time series, per-model, per-session and per-account rollups, limits with forecasts, top prompts, health and recent alerts. `tz` is the viewer's UTC offset in minutes. `from` and `to` (Unix seconds) pick a custom range |
| `GET /api/glance` | each account's limits and pace, for the tray icon |
| `GET /api/alerts` | recent alerts |
| `GET /api/export.csv?from=&to=&account=` | one row per request (last 30 days if no range) |
| `GET /api/sessions/<id>` | requests in one session |
| `GET /healthz` | liveness and version |
| `GET /api/admin/accounts` | accounts, keys (last 4 characters), sign-ins without a name, profiles on this computer |
| `POST /api/admin/accounts` `{name, wire_local?, config_dir?, launcher?}` | add an account; returns its key and connect commands |
| `POST /api/admin/accounts/<name>/link` | fresh connect commands for another computer |
| `POST /api/admin/accounts/<name>/view-link` `{off?}` | a read-only link for that account (the same one until turned off) · `{"off": true}` turns it off |
| `POST /api/admin/aliases` `{identity, name}` | name a sign-in and move its history |
| `DELETE /api/admin/accounts/<name>?disconnect=1` | revoke its key (and undo the profile on this computer) |
| `GET /api/admin/updates` | installed version, latest release, mode, last result |
| `POST /api/admin/updates` `{mode}` | `off`, `weekly` or `release` |
| `POST /api/admin/updates/check` · `/apply` · `/rollback` | check GitHub now · install the newer release now · go back to the previous version |
| `GET` · `POST /api/admin/settings` | read · change settings (partial JSON, validated) |
| `POST /api/admin/settings/port` `{port}` | move the server (Windows install) |
| `POST /api/admin/alerts/test` | send a test notification |
| `GET /api/admin/backup.zip` | download a backup (no keys) |
| `POST /api/admin/backups` · `GET /api/admin/backups/<name>` | save a backup in `data/backups` · download one |
| `POST /api/admin/restore` | restore a zip upload (`Content-Type: application/zip`, `?import_keys=1`) or `{name, import_keys?}` of a saved backup; keeps this computer's keys unless `import_keys` and the backup holds keys |
| `GET /connect/<code>.ps1` · `.sh` | the one-line setup scripts (no auth needed, expire after 15 minutes) |
| `GET /dist/<file>` | `statusline.py`, `connect.py`, installer scripts, for connect mode |

Once any key exists, the ingest endpoints and everything under `/api` need
`Authorization: Bearer <key>`: no key or an unknown one gets 401, a key used outside its
role gets 403 (see *What each key can do*). The ingest endpoints take sending keys,
`/api` takes view links and the admin key, and `/api/admin` needs the admin key and
accepts JSON from the same origin only. Adding the first account to an open server creates an admin key,
and the dashboard picks it up automatically. Setting up a profile on this computer
only works for requests coming from this computer.

## Troubleshooting

**The status line works but there are no per-request numbers.** Check that telemetry
is arriving: run the server with `-v` (on Windows, see `data\server.log`), send a
prompt, and look for `otlp: +N api_request`. If nothing shows up, run Claude Code once
with `OTEL_LOGS_EXPORTER=console` to confirm it emits events on your plan.

**The limit meters are empty.** They come from the status line, and only on Pro and
Max. Claude Code reports them with each response it gets, so they appear after the
first message of a session.

**The limits don't move when I use the Claude app.** In the desktop app's **Code** tab
and in VS Code they should, through the [mod](#limits-from-the-desktop-app-and-vs-code):
check that `/plugin` lists `io-meter` as enabled, and if it isn't there yet, start one
more session. Chats in the web, desktop and mobile apps share your plan's limits with
Claude Code, but they have no feed, and reading claude.ai or reusing your sign-in would
break [Anthropic's terms](#staying-inside-anthropics-terms). So the meters update at
Claude Code's next report, and that reading includes everything you did in the chat
apps in the meantime. Until then each meter says how old its reading is. For the live
number, see [claude.ai/settings/usage](https://claude.ai/settings/usage).

**"Unauthorized" on the dashboard.** Open it through the Start menu shortcut, or add
`#token=<admin key>`. The key is in `accounts.json` (on Windows, under `data\`).

**`claude-work` isn't found.** Open a *new* terminal, because PATH changes only reach
new ones. On macOS/Linux, make sure `~/.local/bin` is on your PATH.

**The connect command says the link expired.** Click **Set up another computer** next
to the account for a fresh one.

**Port in use.** Change it under **Settings → Server**, or re-run the installer with
`-Port 8899`. Either way the server moves and every profile it wired on this computer
follows. Computers connected through a link need a fresh setup command.

**No desktop notifications.** Try **Settings → Alerts → Send a test notification**. On
Windows, check that Focus Assist / Do not disturb is off and that notifications are
allowed for Windows PowerShell. On Linux, `notify-send` (libnotify) must be installed.
Alerts always appear on the dashboard either way.

**The tray icon is missing.** Windows may have tucked it under the ^ arrow: drag it next
to the clock. If you closed it, it comes back at the next sign-in, or turn it off and on
under **Settings → Server**.

**Cost looks high for a Pro plan.** It's Claude Code's API list-price estimate, so it
shows what the same usage would cost on the API. Subscriptions aren't billed per token.

## Development

CI runs the tests on Linux and Windows, a full install, upgrade, self-update and
uninstall on Windows, and Claude Code's own `plugin validate` and `plugin test` on the
mod. macOS runs are on hold. Set the repository variable `MACOS_CI` to `true` to
bring them back.

```bash
python3 tools/ci_tests.py                   # all tests (end-to-end against a real server)
python3 app/server.py -v &                  # run locally
python3 tools/fake_feed.py --multi          # two simulated accounts
cd app/mod/io-meter && claude plugin test   # the mod's tests (needs Claude Code)
```

```
app/        server.py · statusline.py · connect.py · updater.py · dashboard.html · VERSION
            insights.py (forecasts, hints, health, export) · alerts.py · config.py · backup.py
            tray.ps1 (Windows tray icon) · static/ (app icons, manifest, service worker)
            mod/ (the io-meter Claude Code mod and its one-plugin marketplace, with tests)
install/    install.ps1 · uninstall.ps1   (Windows, per-user)
tools/      fake_feed.py (simulated Claude Code data) · fake_release.py (CI self-update) · ci_tests.py
tests/      test_server.py · test_admin.py · test_connect.py · test_updater.py
            test_insights.py · test_settings.py
.github/    CI on every push · release workflow on v* tags
examples/   settings.example.json · accounts.example.json
```

## Publishing a release

Releases are what installs update to, so publishing one is deliberate:

1. Set the new version in `app/VERSION` (for example `0.4.1`).
2. Add a `## v0.4.1 — <date>` section at the top of [CHANGELOG.md](CHANGELOG.md).
   That section becomes the release notes.
3. Commit and push to `main`, then publish in either of these ways:
   - **On GitHub** (works from a phone browser): **Actions → Release → Run workflow**,
     on `main`.
   - **From a terminal:** `git tag v0.4.1 && git push origin v0.4.1`

The [Release workflow](.github/workflows/release.yml) then:

1. checks that the tag matches `app/VERSION` and that the changelog has an entry for it
2. runs the tests on Linux, Windows and macOS, plus a real install → upgrade →
   uninstall on Windows
3. builds `app.zip` and `install.ps1` from that same commit with
   [tools/package.py](tools/package.py) (reproducible: rebuilding from the tag gives the
   same bytes), attests both (signed build provenance through GitHub's OIDC identity),
   and publishes the GitHub release with your changelog section as the notes and
   `app.zip`, `install.ps1` and `SHA256SUMS` attached

If any step fails, nothing is published, so no install sees it. Use one of these two
ways rather than GitHub's *Draft a new release* button, because the workflow creates
the release itself.

## License

[MIT](LICENSE). Not affiliated with or endorsed by Anthropic. "Claude" is a trademark of Anthropic, PBC.
