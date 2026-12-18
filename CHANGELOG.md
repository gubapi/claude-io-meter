# Changelog

Installs update to the newest release listed here (see [Automatic updates](README.md#automatic-updates)).
Each section becomes that release's notes on GitHub.

## Unreleased

**Security**
- Keys now have roles. Profiles send with a **sending key** that can't open the
  dashboard; a **view link** reads one account, nothing else; the **admin key** manages
  and reads everything but no longer sends. Before, a profile set up without an account
  name sent with the admin key, so anyone who could read that profile's `settings.json`
  could open the dashboard, change settings and download backups. The installer now
  gives every profile a sending key. Using a key outside its role gets a 403.
- At start, the server moves profiles on its own computer that still send with the admin
  key to a sending key (checked before it's handed out; hand-edited settings stay).
  Keys from v0.6.1 keep working during a transition: an old admin key can still send and
  the dashboard warns while it does, and old account keys still send and read their own
  account. A later release will stop taking data sent with the admin key.
- A sending key without an account can no longer write into, or get the limit forecast
  of, an account that has a key of its own.
- Accounts → *View link* makes a read-only link for one account; it can be turned off.
- Installs and updates are verified before anything is unpacked or run. Releases now
  carry `app.zip` and `install.ps1`, built from the commit the tests passed on
  (reproducibly, by `tools/package.py`) and attested with signed build provenance. The
  installer and the updater check that the download matches the SHA-256 GitHub lists
  and that GitHub holds an attestation from this repository's release workflow (main or
  the release tag); with the GitHub CLI installed they also check its signature, and
  `-Verify strict` / *Updates → Verification → Strict* requires that. A failed check
  changes nothing. Before, the updater unpacked and imported a tag archive after only
  checking its layout, and the installer fell back to `main` when it couldn't find a
  release; now it stops instead (`-Ref <branch>` is an explicit, unverified development
  install). What was checked is kept with each version (`app/RELEASE.json`), so the
  previous version keeps its own, and an update's temporary files are removed only once
  the new version has started and read the database.
- The update that brings verification is still downloaded by the old updater. To verify
  it as well, run the install line instead of *Update now*.
- Computers connected to your server no longer take code from it. Before, a status line
  on another computer replaced its own scripts and the mod's files with whatever the
  server offered at `/dist` whenever the server reported another version. Now the server
  only says which version it runs; the status line starts `connect.py self-update` in a
  separate process (at most every 6 hours), which gets that release from GitHub,
  verifies it like the server's own updates, and swaps in the client files all at once,
  keeping the previous ones in `app.previous-client`. `connect.py updates manual` turns
  that into a notice in the status line. The dashboard's connect commands now carry only
  configuration (server, sending key, account); the files come from the verified
  release, and the mod is never completed from a server.
- Computers set up by v0.6.1 and earlier make one last copy from the server's `/dist`
  (kept, with `verify.py` added, for that transition) and update from GitHub after that.
- Backups no longer hold keys. Before, every backup (downloads, weekly snapshots) carried
  `accounts.json` with working keys. Now what the dashboard saves and hands out is
  portable: the history, the exportable settings and the names given to sign-ins, with
  a manifest saying so (format 2, mode, components, whether credentials are inside).
  Restoring keeps this computer's keys and accounts, lists accounts in the restored
  history that have no key here, and keeps settings the backup doesn't carry (such as
  the update policy). The complete state, keys included, is saved to `data/recovery`
  before every restore; the dashboard never lists or serves it.
- Backups from v0.6.1 and earlier still restore; their keys are imported only when you
  choose to. At start, such backups in `data/backups` move to `data/recovery/legacy`,
  leaving a copy without keys in their place.

**Fixes**
- Reconnecting a profile with `--no-telemetry` (or the installer's `-NoTelemetryConfig`)
  said telemetry was off but left the meter's settings in place, even after
  disconnecting. It now takes back the entries the meter wrote and restores the values
  that were there before, including empty ones. Entries changed by hand since are left
  as they are.
- Disconnecting no longer deletes a telemetry variable the user had already set to the
  same value the meter uses.
- A profile whose `settings.json` can't be written now reports an error and keeps its
  earlier record, so the next attempt cleans up correctly.
- Restoring a backup is all or nothing. Before, the database was replaced first, so a
  failure writing the keys or settings left a mix of old and new. Now the backup is
  checked on copies (allowed files only, size, JSON shape, settings validation, database
  integrity, migrations), the current state is saved with a journal, and the backup is
  applied while incoming data waits. If anything fails, the database, keys and settings
  all go back, including a file that didn't exist before. A restore cut short by a crash
  is undone when the server next starts. Account and settings changes wait for a running
  restore; data that arrives meanwhile is written afterwards, not lost.

## v0.6.1 — 2026-12-17

**Fixes**
- Updating to v0.6.0 didn't turn the io-meter mod on. Updates leave Claude Code's
  settings alone, so the step that adds the mod never ran. Now the server, once after
  each update, adds the mod to the profiles this computer connected earlier, and
  changes nothing else in their settings. Profiles set up with `--no-mod`, and ones that
  no longer use the meter's status line, are left as they are. CI now checks this on
  Windows with a profile wired by an older version.

## v0.6.0 — 2026-12-17

**Limits from the desktop app and VS Code**
- A small Claude Code mod, `io-meter`, sends the plan's 5-hour and 7-day limits, the
  context window's fill and the cost estimate from Claude Code in the desktop app's
  Code tab, the VS Code extension and `claude -p`. Until now they only came from the
  terminal's status line. It sends numbers, the model and the project's folder name,
  never prompts or replies, and does nothing in a terminal.
- Setup turns it on for each connected profile, and the update turns it on for the
  profiles you added earlier. Where the `claude` command is installed it's on from the
  next session; in a desktop-only setup, from the session after next. `-NoMod` or
  `--no-mod` leaves it out, and the uninstaller removes it.
- Computers connected through an Accounts link fetch the mod from your server, and keep
  it in step with the server's version like the status line.
- CI runs Claude Code's `plugin validate` and `plugin test` on the mod, and checks that
  the Windows installer turns it on and the uninstaller takes it out.

The web, desktop and mobile chat apps still have no feed: their usage shows up at
Claude Code's next report.

## v0.5.3 — 2026-12-17

**Security**
- The installer no longer prints the dashboard link with its admin key. During a
  self-update that output goes to `data\update.log`, so the key ended up in the log.
  The installer now points to the Start menu shortcut (which opens the dashboard signed
  in) and prints the plain address. The next update deletes the old `update.log`, or you
  can delete it yourself now. CI checks that the update logs don't contain the key.

## v0.5.2 — 2026-12-17

A maintenance release to check that updates install from the dashboard. Nothing about
how the app works has changed.

If you're on Windows with v0.4.0 or v0.5.0, run the install line once (see v0.5.1). From
v0.5.1 on, **Updates → Update now** installs this release, and **Roll back to 0.5.1** is
there afterwards.

## v0.5.1 — 2026-12-17

**If you're on Windows with v0.4.0 or v0.5.0, run the install line once:**

```powershell
irm https://github.com/gubapi/claude-io-meter/releases/latest/download/install.ps1 | iex
```

Those versions can't update themselves (see the first fix), so **Update now** stays on
"Updating" there. Your history, keys and settings are kept. After this, updates install
from the dashboard again.

**Fixes**
- Windows self-update: the updater started the installer with no console and no output
  handles, and Windows PowerShell can quit during startup like that without a word.
  It now gets a hidden console of its own, its output goes to `data\update-launch.log`,
  and if it stops early the Updates panel shows why instead of spinning. CI now runs a
  real self-update through the server's Update button.
- With several accounts, only the account that reported last had limits on the
  dashboard and in the tray. Each account now shows its own.

**Changes**
- Each limit meter shows how old its reading is once it's more than 15 minutes old.
  Limits come from Claude Code, so use in the Claude apps (which shares the same limits)
  shows up at Claude Code's next request. The tray tooltip marks old readings too.

## v0.5.0 — 2026-12-17

**Alerts and forecasts**
- Desktop notifications when the 5-hour or 7-day limit passes 80% and 95% (adjustable),
  once per window and account. Windows, macOS and Linux (`notify-send`).
- A pace forecast: *at this pace you'll hit the 5-hour limit in 25m*. It's on the
  dashboard meters, in the status line (`5h 72% ⚠35m`), and sends a notification when
  the limit is less than 30 minutes away and comes before the reset.
- A note when a window you were warned about resets.
- Windows tray icon with the fullest 5-hour window as a ring and percentage, per-account
  numbers on hover, and shortcuts to the dashboard, Updates and Settings.

**Where the tokens go**
- Most expensive prompts: the requests each prompt caused, their tokens and cost. Click
  one to open its session.
- Cached % for each session, tips for sessions that re-read a huge context or keep
  losing their cache, and a `/compact?` hint in the status line at 80% context.
- Health warnings: a profile whose status line reports but whose telemetry is missing,
  an account key that never sent data, an account that went quiet, a failed update.

**Dashboard**
- Settings: alerts, status line parts and compact mode (with a live preview, applied to
  every connected computer), history length, port (Windows install), tray icon.
- Backups: weekly automatic snapshots, download, save, and restore from a saved backup
  or a file. Restoring saves the current state first.
- Custom date range and CSV export.
- Installs to a phone's home screen and remembers its key. Settings → Phone walks
  through private access from anywhere with `tailscale serve`.
- Roll back to the previous version from Updates. Automatic updates then skip the
  version you left.

**Fixes**
- The newest 5-hour and 7-day values are tracked separately, so a status line update
  that carries only one window no longer blanks the other.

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
