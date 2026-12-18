"""
Automatic updates for claude-io-meter, following GitHub Releases.

Only versions published as a Release are installed; everyday pushes to the
branch are not. A release's tag is its version (v0.4.1 -> 0.4.1), and an
install moves forward only: it updates when the latest release is newer than
its own app/VERSION, never to an older one.

Modes (set in the dashboard, stored in data/config.json):
    off       never check on its own ("Check now" still works)
    weekly    check once a week and install a newer release (the default wherever
              the app can update itself)
    release   check every hour, so a new release arrives within about an hour

GitHub can't reach into your computer, so "when released" means "poll often".
The hourly check is one conditional request (an ETag), and GitHub doesn't
count 304 answers against its rate limit.

Before an update is applied, the release's app.zip is downloaded and verified
before anything is unpacked (verify.py): its SHA-256 must match the one GitHub
lists for the asset, and GitHub must hold a build provenance attestation saying
release.yml built those bytes from this repository (main or the release tag);
with the GitHub CLI installed, or the "strict" policy, the signature is checked
too. Only then is it unpacked into data/ and smoke-tested: its VERSION must match
the release tag, every .py must compile, and a separate Python process must import
the new server and open a database. The evidence is kept as app/RELEASE.json, so
app.previous carries its own. Then it is swapped in:

    windows   the new install/install.ps1 runs with -Update. It stops the server,
              copies the files (data, keys and settings stay), refreshes Python if
              the pinned version changed, and starts the server again. Output
              goes to data/update.log.
    files     plain copy or zip (Linux/macOS service, manual setups): the app
              folder is backed up to app.previous, the new files are copied in,
              and the server restarts itself.
    git/docker   not updated in place: use git pull or rebuild the image.
                 Checking still works, so the dashboard can tell you.

Rollback: before every update the current app folder is kept as app.previous.
"Roll back" copies it back and restarts, and the release it came from is then
skipped by automatic updates (Update now still installs it on request).
"""
from __future__ import annotations

import io
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

try:
    import verify
except ImportError:  # imported as app.updater
    from . import verify

HERE = Path(__file__).resolve().parent
MODES = {"off": None, "weekly": 7 * 86400, "release": 3600}
REQUIRED = ("app/server.py", "app/statusline.py", "app/connect.py", "app/dashboard.html",
            "app/VERSION", "install/install.ps1", "install/uninstall.ps1")
STAGE_PREFIX = "iometer-update-"


class UpdateError(Exception):
    pass


def parse_version(v):
    """'v1.2.3' / '1.2.3-beta' -> (1, 2, 3); None if it isn't a version."""
    m = re.match(r"^[vV]?(\d+)(?:\.(\d+))?(?:\.(\d+))?", str(v or "").strip())
    if not m:
        return None
    return tuple(int(x or 0) for x in m.groups())


def is_newer(candidate, installed) -> bool:
    c, i = parse_version(candidate), parse_version(installed)
    if c is None:
        return False
    if i is None:  # "dev" or unknown: any real release is an improvement
        return True
    return c > i


def _read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8-sig") or "null") or default
    except (OSError, ValueError):
        return default


def _write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _tail(path: Path, lines=2, skip_first=False) -> str:
    """Last lines of a log, whether PowerShell wrote it as UTF-16 or UTF-8."""
    try:
        raw = path.read_bytes()
    except OSError:
        return ""
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = raw.decode("utf-16", "replace")
    else:
        text = raw.decode("utf-8-sig", "replace")
    rows = [r.strip() for r in text.splitlines() if r.strip()]
    if skip_first:
        rows = rows[1:]
    return " | ".join(rows[-lines:])


def _read_text(path: Path, default=""):
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return default


class Updater:
    def __init__(self, app_dir=HERE, data_dir=None, restart=None, log=None,
                 api=None, download=None, repo=None, kind=None, self_check=None, gh=False):
        self.app = Path(app_dir).resolve()
        self.root = self.app.parent
        self.data = Path(data_dir) if data_dir else self.root / "data"
        self.cfg_path = self.data / "config.json"
        self.state_path = self.data / "update-state.json"
        self.api = (api or os.environ.get("IOMETER_UPDATE_API") or "https://api.github.com").rstrip("/")
        self.download = download  # unused since releases carry a verified app.zip
        install = _read_json(self.data / "install.json", {}) or {}
        self.repo = repo or install.get("repo") or os.environ.get("IOMETER_REPO") or "gubapi/claude-io-meter"
        self._restart = restart
        self._self_check = self_check  # after an update lands: can the new version read the data?
        self._gh = gh  # False: look for the GitHub CLI; None: don't use it; or a path
        self._log = log or (lambda m: sys.stderr.write(f"updater: {m}\n"))
        self._lock = threading.RLock()
        self.busy = False
        self.kind, self.reason = (kind, None) if kind else self._detect_kind()
        self._settle_pending()
        self._clean_stages()

    # ------------------------------------------------------------------ setup
    def _detect_kind(self):
        if Path("/.dockerenv").exists() or os.environ.get("IOMETER_IN_DOCKER"):
            return "docker", "Running in Docker: rebuild or pull the image to update."
        if (self.root / ".git").exists():
            return "git", "This is a git checkout: update it with git pull."
        if os.name == "nt" and (self.root / "install.ps1").exists() and (self.root / "python").is_dir():
            return "windows", None
        return "files", None

    @property
    def can_apply(self) -> bool:
        return self.kind in ("windows", "files")

    def _settle_pending(self):
        """After the Windows installer restarted us: did the update land?"""
        st = self.state()
        pending = st.get("pending")
        if not pending:
            return
        if self.busy and time.time() - pending.get("at", 0) <= 600:
            return  # still running
        self.busy = False
        if self.version == pending.get("version") or (
                parse_version(self.version) and not is_newer("v" + str(pending.get("version")), self.version)):
            # landed, or a newer version was installed some other way (e.g. the install line)
            problem = self._check_running()
            self._save(pending=None, failed=None if not problem else pending.get("tag"),
                       last_result={"ok": not problem, "tag": pending.get("tag"), "version": self.version,
                                    "at": time.time(), **({"error": problem} if problem else {})})
            if not problem:
                self._clean_stages(everything=True)
        elif time.time() - pending.get("at", 0) > 600:
            self._save(pending=None, failed=pending.get("tag"),
                       last_result={"ok": False, "tag": pending.get("tag"), "at": time.time(),
                                    "error": "the installer didn't finish; see data/update.log"})

    def _check_running(self):
        """None when the running version can read its data, else what went wrong."""
        if not self._self_check:
            return None
        try:
            self._self_check()
            return None
        except Exception as e:
            return (f"{self.version} started but couldn't read the data ({type(e).__name__}); "
                    "use Roll back in Updates")

    def _clean_stages(self, everything=False):
        try:
            for d in self.data.glob(STAGE_PREFIX + "*"):
                if d.is_dir() and (everything or time.time() - d.stat().st_mtime > 3600):
                    shutil.rmtree(d, ignore_errors=True)
        except OSError:
            pass

    # ------------------------------------------------------------------ config / state
    @property
    def mode(self) -> str:
        m = ((_read_json(self.cfg_path, {}) or {}).get("updates") or {}).get("mode")
        if m == "push":  # earlier name for the hourly mode
            m = "release"
        if m in MODES:
            return m
        return "weekly" if self.can_apply else "off"  # installs that can update do, weekly

    @property
    def verify_policy(self) -> str:
        v = ((_read_json(self.cfg_path, {}) or {}).get("updates") or {}).get("verify")
        return v if v in verify.POLICIES else "auto"

    def evidence(self, folder=None):
        """What was checked about the version in `folder` (app/ by default), if anything."""
        folder = Path(folder) if folder else self.app
        ev = _read_json(folder / "RELEASE.json", None)
        if isinstance(ev, dict) and parse_version(str(ev.get("tag") or "")) == parse_version(
                _read_text(folder / "VERSION")):
            return ev
        return None

    def set_mode(self, mode: str | None = None, verify_policy: str | None = None) -> None:
        if mode is not None and mode not in MODES:
            raise UpdateError("mode must be off, weekly or release")
        if verify_policy is not None and verify_policy not in verify.POLICIES:
            raise UpdateError("verify must be auto or strict")
        cfg = _read_json(self.cfg_path, {}) or {}
        if mode is not None:
            cfg.setdefault("updates", {})["mode"] = mode
        if verify_policy is not None:
            cfg.setdefault("updates", {})["verify"] = verify_policy
        _write_json(self.cfg_path, cfg)

    def state(self) -> dict:
        return _read_json(self.state_path, {}) or {}

    def _save(self, **kw) -> dict:
        with self._lock:
            st = self.state()
            st.update(kw)
            _write_json(self.state_path, st)
            return st

    @property
    def version(self) -> str:
        return _read_text(self.app / "VERSION", "dev") or "dev"

    def status(self) -> dict:
        self._settle_pending()
        st = self.state()
        latest = st.get("latest")
        return {
            "mode": self.mode, "kind": self.kind, "can_apply": self.can_apply, "reason": self.reason,
            "version": self.version, "repo": self.repo,
            "releases_url": f"https://github.com/{self.repo}/releases",
            "last_check": st.get("last_check"), "latest": latest,
            "available": bool(latest and is_newer(latest.get("version"), self.version)),
            "no_releases": bool(st.get("no_releases")), "busy": self.busy,
            "pending": st.get("pending"), "last_result": st.get("last_result"),
            "check_error": st.get("check_error"), "skipped": st.get("skip"),
            "previous_version": self.previous_version(),
            "verify": self.verify_policy, "evidence": self.evidence(),
            "previous_evidence": self.evidence(self.root / "app.previous")
            if self.previous_version() else None,
        }

    def previous_version(self):
        prev = self.root / "app.previous"
        v = _read_text(prev / "VERSION") if (prev / "server.py").is_file() else ""
        return v or None

    # ------------------------------------------------------------------ GitHub
    def _get(self, url, etag=None, accept="application/vnd.github+json", timeout=20):
        headers = {"Accept": accept, "User-Agent": "claude-io-meter-updater"}
        if etag:
            headers["If-None-Match"] = etag
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, r.headers, r.read()
        except urllib.error.HTTPError as e:
            if e.code in (304, 404):
                return e.code, e.headers, b""
            raise

    def check(self) -> dict:
        """Ask GitHub for the latest release. Never installs anything by itself."""
        with self._lock:
            st = self.state()
            try:
                status, headers, body = self._get(f"{self.api}/repos/{self.repo}/releases/latest",
                                                  etag=st.get("etag"))
            except Exception as e:
                self._save(last_check=time.time(), check_error=f"couldn't reach GitHub: {e}")
                raise UpdateError(f"couldn't reach GitHub: {e}")
            now = time.time()
            if status == 404:  # nothing published yet
                self._save(last_check=now, latest=None, etag=None, no_releases=True, check_error=None)
            elif status == 304 and st.get("latest"):
                self._save(last_check=now, check_error=None)
            else:
                r = json.loads(body)
                tag = r.get("tag_name") or ""
                latest = {
                    "tag": tag, "version": tag.lstrip("vV"), "name": r.get("name") or tag,
                    "notes": (r.get("body") or "").strip()[:600], "date": r.get("published_at"),
                    "url": r.get("html_url"),
                }
                self._save(last_check=now, latest=latest, etag=headers.get("ETag"),
                           no_releases=False, check_error=None)
            return self.status()

    # ------------------------------------------------------------------ apply
    def apply(self, tag=None) -> dict:
        if not self.can_apply:
            raise UpdateError(self.reason or "updates can't be installed here")
        with self._lock:
            if self.busy:
                raise UpdateError("an update is already running")
            self.busy = True
        latest = self.state().get("latest") or {}
        tag = tag or latest.get("tag")
        try:
            if not tag:
                raise UpdateError("no release to install; check for updates first")
            if not is_newer(tag, self.version):
                raise UpdateError(f"{tag} isn't newer than the installed {self.version}")
            if self.state().get("skip") == tag:
                self._save(skip=None)  # asked for explicitly
            top = self._stage(tag)
            self._smoke_test(top / "app")
            if self.kind == "windows":
                self._apply_windows(top, tag)
            else:
                self._apply_files(top, tag)
        except Exception as e:
            self.busy = False
            self._save(failed=tag, last_result={"ok": False, "tag": tag, "at": time.time(),
                                                "error": str(e)[:300]})
            self._log(f"update to {tag} failed: {e}")
            raise UpdateError(str(e)) from e
        if self.kind != "windows":  # on Windows the installer restarts us; stay busy until then
            self.busy = False
        return self.status()

    def _release(self, tag: str) -> dict:
        ref = urllib.parse.quote(tag, safe="")
        try:
            status, _, body = self._get(f"{self.api}/repos/{self.repo}/releases/tags/{ref}")
        except Exception as e:
            raise UpdateError(f"couldn't reach GitHub: {e}")
        if status != 200 or not body:
            raise UpdateError(f"couldn't find release {tag}")
        return json.loads(body)

    def _fetch(self, url, accept="application/vnd.github+json"):
        if not verify.safe_url(url):
            raise UpdateError("refusing a download that isn't over HTTPS")
        return self._get(url, accept=accept, timeout=120)

    def _stage(self, tag: str) -> Path:
        """Download the release's app.zip, verify it, then unpack and check it."""
        rel = self._release(tag)
        asset = next((a for a in rel.get("assets") or [] if a.get("name") == "app.zip"), None)
        if not asset:
            raise UpdateError(f"release {tag} has no app.zip package to verify (releases before "
                              "verified packages need the install line)")
        status, _, blob = self._fetch(asset.get("browser_download_url") or "", "application/octet-stream")
        if status != 200 or not blob:
            raise UpdateError(f"couldn't download {tag}")
        try:  # nothing is unpacked, imported or run before this passes
            evidence = verify.verify_asset(blob, asset, self.repo, tag, self.api,
                                           lambda u: self._fetch(u), self.verify_policy, gh=self._gh)
        except verify.VerifyError as e:
            raise UpdateError(f"{tag} failed verification: {e}")
        self.data.mkdir(parents=True, exist_ok=True)
        stage = Path(tempfile.mkdtemp(prefix=STAGE_PREFIX, dir=self.data))
        try:
            with zipfile.ZipFile(io.BytesIO(blob)) as z:
                for name in z.namelist():  # refuse paths that escape the stage folder
                    if name.startswith(("/", "\\")) or ".." in Path(name).parts:
                        raise UpdateError(f"unsafe path in archive: {name}")
                z.extractall(stage)
        except zipfile.BadZipFile:
            raise UpdateError("the download isn't a valid zip")
        tops = [d for d in stage.iterdir() if d.is_dir()]
        if len(tops) != 1:
            raise UpdateError("unexpected archive layout")
        top = tops[0]
        missing = [f for f in REQUIRED if not (top / f).is_file()]
        if missing:
            raise UpdateError("the release is missing " + ", ".join(missing))
        inside = _read_text(top / "app" / "VERSION")
        if parse_version(inside) != parse_version(tag):
            # installing it would leave us "behind" the tag and retry forever
            raise UpdateError(f"release {tag} contains app/VERSION {inside or '(empty)'}")
        evidence.update({"checked_at": time.time(), "by": "updater"})
        _write_json(top / "app" / "RELEASE.json", evidence)
        return top

    def _python(self) -> str:
        exe = Path(sys.executable)
        if exe.name.lower() == "pythonw.exe" and (exe.parent / "python.exe").exists():
            return str(exe.parent / "python.exe")
        return str(exe)

    def _smoke_test(self, new_app: Path) -> None:
        for py in new_app.glob("*.py"):
            try:
                compile(py.read_text(encoding="utf-8"), str(py), "exec")
            except SyntaxError as e:
                raise UpdateError(f"{py.name} doesn't compile: {e}")
        probe = ("import sys; sys.path.insert(0, sys.argv[1]); "
                 "import server, connect, statusline, updater; "
                 "s = server.Store(':memory:'); s.summary(24, 0); print('ok')")
        flags = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW
        try:
            r = subprocess.run([self._python(), "-c", probe, str(new_app)], cwd=str(new_app),
                               capture_output=True, text=True, timeout=60, creationflags=flags)
        except subprocess.TimeoutExpired:
            raise UpdateError("the new version's self-test timed out")
        if r.returncode != 0 or "ok" not in r.stdout:
            tail = (r.stderr or r.stdout or "").strip().splitlines()[-1:] or ["no output"]
            raise UpdateError(f"the new version failed its self-test: {tail[0][:200]}")

    def _apply_files(self, top: Path, tag: str) -> None:
        self._keep_previous()
        for item in (top / "app").iterdir():
            dest = self.app / item.name
            if item.is_dir():
                shutil.copytree(item, dest, dirs_exist_ok=True)
            else:
                shutil.copy2(item, dest)
        shutil.rmtree(top.parent, ignore_errors=True)
        self._save(failed=None, pending=None,
                   last_result={"ok": True, "tag": tag, "version": self.version, "at": time.time()})
        self._log(f"updated to {self.version}; restarting")
        if self._restart:
            self._restart()

    def _keep_previous(self) -> None:
        backup = self.root / "app.previous"
        if backup.exists():
            shutil.rmtree(backup, ignore_errors=True)
        shutil.copytree(self.app, backup, ignore=shutil.ignore_patterns(
            "__pycache__", "*.db", "*.db-*", "accounts.json", "*.log"))

    def _apply_windows(self, top: Path, tag: str) -> None:
        self._keep_previous()
        q = lambda p: "'" + str(p).replace("'", "''") + "'"
        log = self.data / "update.log"
        launch_log = self.data / "update-launch.log"
        for f in (log, launch_log):
            try:
                f.unlink()
            except OSError:
                pass
        script = (f"& {q(top / 'install' / 'install.ps1')} -SourceDir {q(top)} -Update *> {q(log)}; "
                  "if ($global:IoMeterInstallFailed) { exit 1 }")
        args = ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
                "-WindowStyle", "Hidden", "-Command", script]
        self._save(pending={"tag": tag, "version": tag.lstrip("vV"), "at": time.time()})
        # A hidden console of its own (CREATE_NO_WINDOW) and real standard handles. Started
        # with no console at all (DETACHED_PROCESS), Windows PowerShell can exit during
        # startup without a word, which left v0.4.0 installs stuck on "Updating".
        base = 0x08000000 | 0x00000200            # CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
        with open(launch_log, "w", encoding="utf-8") as lf:
            lf.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} starting the installer for {tag}\n")
            lf.flush()
            kw = dict(cwd=str(self.data), stdin=subprocess.DEVNULL, stdout=lf,
                      stderr=subprocess.STDOUT, close_fds=True)
            try:   # leave any job object, so stopping this server can't take the installer with it
                proc = subprocess.Popen(args, creationflags=base | 0x01000000, **kw)
            except OSError:
                proc = subprocess.Popen(args, creationflags=base, **kw)
        self._log(f"installer started for {tag} (pid {proc.pid}); it will restart the server")
        threading.Thread(target=self._watch_installer, args=(proc, tag, log, launch_log),
                         name="installer-watch", daemon=True).start()

    def _watch_installer(self, proc, tag, log, launch_log, timeout=900) -> None:
        """
        A working installer stops this server, so if it exits while we're still here,
        the update didn't happen: say why instead of showing "Updating" forever.
        """
        try:
            code = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            return
        time.sleep(1)
        detail = _tail(log) or _tail(launch_log, skip_first=True) or "it wrote nothing"
        how = f"exit code {code}" if code else "it exited without restarting the server"
        self._save(pending=None, failed=tag, last_result={
            "ok": False, "tag": tag, "at": time.time(),
            "error": f"The installer stopped before updating ({how}): {detail}"[:400]})
        self.busy = False
        self._log(f"installer for {tag} exited early ({how}): {detail}")

    def rollback(self) -> dict:
        """Put app.previous back in place and restart."""
        if not self.can_apply:
            raise UpdateError(self.reason or "rollback isn't available here")
        prev = self.root / "app.previous"
        old = self.previous_version()
        if not old:
            raise UpdateError("there's no previous version to go back to")
        with self._lock:
            if self.busy:
                raise UpdateError("an update is running")
            self.busy = True
        current = self.version
        try:
            self._smoke_test(prev)
            for item in prev.iterdir():
                dest = self.app / item.name
                if item.is_dir():
                    shutil.copytree(item, dest, dirs_exist_ok=True)
                else:
                    shutil.copy2(item, dest)
            shutil.rmtree(prev, ignore_errors=True)
        except Exception as e:
            self.busy = False
            raise UpdateError(f"couldn't roll back: {e}") from e
        skip = "v" + current if parse_version(current) else None
        self._save(skip=skip, pending=None, failed=None,
                   last_result={"ok": True, "rolled_back": True, "from": current, "version": old,
                                "at": time.time()})
        self._log(f"rolled back from {current} to {old}; restarting")
        self.busy = False
        if self._restart:
            self._restart()
        return {"ok": True, "from": current, "to": old, "skipped": skip}

    # ------------------------------------------------------------------ schedule
    def tick(self) -> None:
        self._settle_pending()
        self._clean_stages()
        interval = MODES.get(self.mode)
        if not interval or not self.can_apply or self.busy:
            return
        st = self.state()
        if time.time() - (st.get("last_check") or 0) < interval:
            return
        res = self.check()
        tag = (res.get("latest") or {}).get("tag")
        if res.get("available") and tag and tag not in (st.get("failed"), st.get("skip")):
            self._log(f"installing {tag}")
            self.apply(tag)

    def start(self) -> None:
        def loop():
            time.sleep(60 + random.uniform(0, 240))  # not right at boot, and not all at once
            while True:
                try:
                    self.tick()
                except Exception as e:
                    self._log(f"scheduled check failed: {e}")
                time.sleep(600)
        threading.Thread(target=loop, name="updater", daemon=True).start()
