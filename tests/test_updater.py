"""
Automatic updates from GitHub Releases, tested against a local fake of the
GitHub release API, downloads and attestations. Nothing here talks to the real GitHub.
"""
import http.client
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from unittest import mock
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "app"))

import server  # noqa: E402
import updater  # noqa: E402

sys.path.insert(0, str(ROOT / "tools"))
import fake_release  # noqa: E402

REPO = "o/r"


def build_zip(tag, version=None, server_py=None, extra=None):
    """A GitHub-style tag archive: one top folder holding the repo."""
    version = version or tag.lstrip("v")
    buf = io.BytesIO()
    top = f"r-{tag.lstrip('v')}/"
    with zipfile.ZipFile(buf, "w") as z:
        for sub in ("app", "install"):
            for f in (ROOT / sub).iterdir():
                if not f.is_file() or f.suffix not in (".py", ".html", ".ps1", ""):
                    continue
                data = f.read_bytes()
                if sub == "app" and f.name == "VERSION":
                    data = (version + "\n").encode()
                if sub == "app" and f.name == "server.py" and server_py is not None:
                    data = server_py.encode()
                z.writestr(top + f"{sub}/{f.name}", data)
        z.writestr(top + "README.md", "readme")
        for name, data in (extra or {}).items():
            z.writestr(name, data)
    return buf.getvalue()


class FakeGitHub:
    """GitHub's release API, downloads and attestations (tools/fake_release.py)."""

    def __init__(self):
        self.rel = None       # fake_release.Release, or None -> 404
        self.requests = []
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0),
                                       fake_release.handler(lambda: self.rel, record=self.requests))
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    @property
    def release(self):
        return self.rel

    @release.setter
    def release(self, value):
        assert value is None
        self.rel = None

    def publish(self, tag, tamper=False, attest=True, workflow=fake_release.WORKFLOW, ref=None,
                via_url=False, no_package=False, **zip_kw):
        assets = {} if no_package else {"app.zip": build_zip(tag, **zip_kw)}
        assets["install.ps1"] = b"# installer"
        self.rel = fake_release.Release(tag, assets, tamper=tamper, attest=attest, workflow=workflow,
                                        ref=ref, via_url=via_url)

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


class UpdaterTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.gh = FakeGitHub()
        os.environ["NO_PROXY"] = os.environ["no_proxy"] = "127.0.0.1,localhost"

    @classmethod
    def tearDownClass(cls):
        cls.gh.close()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "claude-io-meter"
        shutil.copytree(ROOT / "app", self.root / "app",
                        ignore=shutil.ignore_patterns("__pycache__", "*.db*", "accounts.json"))
        (self.root / "app" / "VERSION").write_text("0.4.0\n")
        self.data = self.root / "data"
        self.restarts = 0
        self.gh.requests.clear()
        self.gh.release = None

    def tearDown(self):
        self.tmp.cleanup()

    def make(self, kind="files"):
        def restart():
            self.restarts += 1
        return updater.Updater(app_dir=self.root / "app", data_dir=self.data, restart=restart,
                               log=lambda m: None, api=self.gh.base + "/api", repo=REPO, kind=kind,
                               gh=None)

    def version(self):
        return (self.root / "app" / "VERSION").read_text(encoding="utf-8").strip()

    # ------------------------------------------------------------------
    # ---- H1: verified packages ----------------------------------------------
    def assert_refused(self, u, words):
        before = sorted(p.name for p in (self.root / "app").iterdir())
        with self.assertRaises(updater.UpdateError) as cm:
            u.apply()
        self.assertIn(words, str(cm.exception))
        self.assertEqual(self.version(), "0.4.0")
        self.assertEqual(self.restarts, 0)
        self.assertEqual(sorted(p.name for p in (self.root / "app").iterdir()), before)
        self.assertFalse((self.root / "app.previous").exists())
        self.assertEqual(list(self.data.glob("iometer-update-*")), [])  # nothing was unpacked
        self.assertFalse(u.status()["last_result"]["ok"])
        return str(cm.exception)

    def test_tampered_package_is_refused_before_unpacking(self):
        self.gh.publish("v0.5.0", tamper=True)
        u = self.make()
        u.check()
        self.assert_refused(u, "doesn't match the SHA-256")
        self.assertFalse(any("/attestations/" in r for r in self.gh.requests))

    def test_package_without_attestation_is_refused(self):
        self.gh.publish("v0.5.0", attest=False)
        u = self.make()
        u.check()
        self.assert_refused(u, "no build attestation")

    def test_package_built_elsewhere_is_refused(self):
        for kw, words in (({"workflow": ".github/workflows/other.yml"}, "another workflow"),
                          ({"ref": "refs/heads/feature"}, "refs/heads/feature")):
            with self.subTest(**kw):
                self.gh.publish("v0.5.0", **kw)
                u = self.make()
                u.check()
                self.assert_refused(u, words)

    def test_package_built_from_the_tag_is_accepted(self):
        self.gh.publish("v0.5.0", ref="refs/tags/v0.5.0")
        u = self.make()
        u.check()
        u.apply()
        self.assertEqual(self.version(), "0.5.0")
        self.assertEqual(u.status()["evidence"]["ref"], "refs/tags/v0.5.0")

    def test_release_without_a_package_is_not_installed_from_source(self):
        self.gh.publish("v0.5.0", no_package=True)
        u = self.make()
        u.check()
        self.assert_refused(u, "has no app.zip")
        self.assertFalse(any("codeload" in r or "/zip/" in r for r in self.gh.requests))

    def test_compressed_bundle_from_bundle_url(self):
        self.gh.publish("v0.5.0", via_url=True)
        u = self.make()
        u.check()
        u.apply()
        self.assertEqual(self.version(), "0.5.0")
        self.assertTrue(any(r.endswith(".json.sn") for r in self.gh.requests))

    def test_evidence_stays_with_each_version(self):
        self.gh.publish("v0.5.0")
        u = self.make()
        u.check()
        u.apply()
        ev = u.status()["evidence"]
        self.assertEqual((ev["tag"], ev["asset"], ev["ref"], ev["policy"]),
                         ("v0.5.0", "app.zip", "refs/heads/main", "auto"))
        self.assertEqual(len(ev["sha256"]), 64)
        self.assertIn("not checked", ev["signature"])
        self.assertIsNone(u.status()["previous_evidence"])  # 0.4.0 came without one
        self.gh.publish("v0.5.1")
        u.check()
        u.apply()
        st = u.status()
        self.assertEqual(st["evidence"]["tag"], "v0.5.1")
        self.assertEqual(st["previous_evidence"]["tag"], "v0.5.0")
        u.rollback()
        self.assertEqual(u.status()["evidence"]["tag"], "v0.5.0")

    def test_strict_policy_waits_without_gh(self):
        self.gh.publish("v0.5.0")
        u = self.make()
        u.set_mode(verify_policy="strict")
        u.check()
        msg = self.assert_refused(u, "needs the GitHub CLI")
        self.assertIn("gh attestation verify app.zip -R o/r", msg)

    def fake_gh(self, code):
        d = Path(self.tmp.name)
        if os.name == "nt":
            f = d / "gh.cmd"
            f.write_text(f"@echo checked by fake gh 1>&2\r\n@exit /b {code}\r\n")
        else:
            f = d / "gh"
            f.write_text(f"#!/bin/sh\necho 'checked by fake gh' >&2\nexit {code}\n")
            f.chmod(0o755)
        return str(f)

    def test_gh_has_the_last_word(self):
        self.gh.publish("v0.5.0")
        u = self.make()
        u._gh = self.fake_gh(1)
        u.check()
        self.assert_refused(u, "gh attestation verify rejected")
        u._gh = self.fake_gh(0)
        u.set_mode(verify_policy="strict")
        u.apply("v0.5.0")
        self.assertEqual(self.version(), "0.5.0")
        self.assertEqual(u.status()["evidence"]["signature"], "signature checked by gh")

    def test_unreachable_github_keeps_the_current_version(self):
        self.gh.publish("v0.5.0")
        u = self.make()
        u.check()
        u.api = "http://127.0.0.1:9/api"  # nothing listens there
        self.assert_refused(u, "couldn't reach GitHub")

    def test_plain_http_download_is_refused_off_this_computer(self):
        import verify
        self.assertFalse(verify.safe_url("http://example.com/app.zip"))
        self.assertTrue(verify.safe_url("https://github.com/o/r/releases/download/v1/app.zip"))
        self.assertTrue(verify.safe_url("http://127.0.0.1:8899/download/v1/app.zip"))

    def test_update_that_cannot_read_its_data_is_reported(self):
        u = self.make()
        u._save(pending={"tag": "v0.4.0", "version": "0.4.0", "at": time.time()})
        stage = self.data / "iometer-update-x"
        stage.mkdir(parents=True)

        def broken():
            raise RuntimeError("database disk image is malformed")
        u2 = updater.Updater(app_dir=self.root / "app", data_dir=self.data, log=lambda m: None,
                             api=self.gh.base + "/api", repo=REPO, kind="files", self_check=broken, gh=None)
        st = u2.status()
        self.assertFalse(st["last_result"]["ok"])
        self.assertIn("Roll back", st["last_result"]["error"])
        self.assertTrue(stage.exists())  # kept until the update is confirmed
        u2._save(pending={"tag": "v0.4.0", "version": "0.4.0", "at": time.time()})
        u3 = updater.Updater(app_dir=self.root / "app", data_dir=self.data, log=lambda m: None,
                             api=self.gh.base + "/api", repo=REPO, kind="files",
                             self_check=lambda: None, gh=None)
        self.assertTrue(u3.status()["last_result"]["ok"])
        self.assertFalse(stage.exists())  # confirmed: temporary files go

    def test_versions(self):
        self.assertTrue(updater.is_newer("v0.4.1", "0.4.0"))
        self.assertTrue(updater.is_newer("v0.10.0", "0.9.9"))
        self.assertFalse(updater.is_newer("v0.4.0", "0.4.0"))
        self.assertFalse(updater.is_newer("v0.3.9", "0.4.0"))
        self.assertTrue(updater.is_newer("v0.1.0", "dev"))
        self.assertFalse(updater.is_newer("nightly", "0.4.0"))

    def test_no_releases_yet(self):
        s = self.make().check()
        self.assertTrue(s["no_releases"])
        self.assertFalse(s["available"])

    def test_same_or_older_release_is_not_offered(self):
        self.gh.publish("v0.4.0")
        self.assertFalse(self.make().check()["available"])
        self.gh.publish("v0.3.2")
        u = self.make()
        self.assertFalse(u.check()["available"])
        with self.assertRaises(updater.UpdateError):
            u.apply("v0.3.2")  # never downgrade, even when asked
        self.assertEqual(self.version(), "0.4.0")

    def test_new_release_is_downloaded_tested_and_installed(self):
        self.gh.publish("v0.5.0")
        u = self.make()
        s = u.check()
        self.assertTrue(s["available"])
        self.assertEqual(s["latest"]["name"], "Release v0.5.0")
        self.assertEqual(s["latest"]["notes"], "Notes for v0.5.0")
        u.apply()
        self.assertEqual(self.version(), "0.5.0")
        self.assertEqual((self.root / "app.previous" / "VERSION").read_text(encoding="utf-8").strip(), "0.4.0")
        self.assertEqual(self.restarts, 1)
        st = u.status()
        self.assertTrue(st["last_result"]["ok"])
        self.assertFalse(st["available"])
        self.assertEqual(list(self.data.glob("iometer-update-*")), [])

    def test_broken_release_is_refused_and_not_retried(self):
        self.gh.publish("v0.6.0", server_py="def broken(:\n")
        u = self.make()
        u.set_mode("release")
        self.assertTrue(u.check()["available"])
        with self.assertRaises(updater.UpdateError) as cm:
            u.apply()
        self.assertIn("compile", str(cm.exception))
        self.assertEqual(self.version(), "0.4.0")
        self.assertEqual(self.restarts, 0)
        self.assertFalse(u.status()["last_result"]["ok"])
        u._save(last_check=0)   # the next scheduled run leaves the same release alone
        n = len(self.gh.requests)
        u.tick()
        self.assertFalse(any("/download/" in r for r in self.gh.requests[n:]))

    def test_rollback(self):
        u = self.make()
        with self.assertRaises(updater.UpdateError):
            u.rollback()                                  # nothing to go back to yet
        self.gh.publish("v0.5.0")
        u.set_mode("release")
        u.check()
        u.apply()
        self.assertEqual(u.status()["previous_version"], "0.4.0")
        res = u.rollback()
        self.assertEqual((res["from"], res["to"], res["skipped"]), ("0.5.0", "0.4.0", "v0.5.0"))
        self.assertEqual(self.version(), "0.4.0")
        self.assertFalse((self.root / "app.previous").exists())
        self.assertEqual(self.restarts, 2)
        st = u.status()
        self.assertEqual(st["skipped"], "v0.5.0")
        self.assertIsNone(st["previous_version"])
        self.assertTrue(st["last_result"]["rolled_back"])
        u._save(last_check=0)                             # the schedule leaves v0.5.0 alone
        n = len(self.gh.requests)
        u.tick()
        self.assertFalse(any("/download/" in r for r in self.gh.requests[n:]))
        self.assertEqual(self.version(), "0.4.0")
        self.gh.publish("v0.5.1")                         # a newer release is installed again
        u._save(last_check=0)
        u.tick()
        self.assertEqual(self.version(), "0.5.1")

    def test_update_now_installs_a_skipped_release(self):
        self.gh.publish("v0.5.0")
        u = self.make()
        u.check()
        u.apply()
        u.rollback()
        u.check()
        u.apply("v0.5.0")                                 # asked for explicitly
        self.assertEqual(self.version(), "0.5.0")
        self.assertIsNone(u.status()["skipped"])

    def test_windows_installer_launch(self):
        """The installer gets a hidden console and real handles, and an early exit is reported."""
        u = self.make(kind="windows")
        u.busy = True
        top = Path(self.tmp.name) / "stage" / "claude-io-meter-0.5.1"
        calls = []
        log = self.data / "update.log"

        class FakeProc:
            pid = 4242

            def __init__(self, args, creationflags=0, **kw):
                calls.append((args, creationflags, kw))
                self.out = kw["stdout"]

            def wait(self, timeout=None):
                # PowerShell's *> writes UTF-16
                log.write_bytes("\ufeffStep 4 Starting the server\r\nPort 8787 is already in use.\r\n".encode("utf-16-le"))
                return 1

        self.data.mkdir(parents=True, exist_ok=True)
        with mock.patch.object(updater.subprocess, "Popen", FakeProc), \
             mock.patch.object(updater.time, "sleep", lambda s: None):
            u._apply_windows(top, "v0.5.1")
            for th in threading.enumerate():
                if th.name == "installer-watch":
                    th.join(5)
        args, flags, kw = calls[0]
        self.assertFalse(flags & 0x00000008, "must not be DETACHED_PROCESS")
        self.assertTrue(flags & 0x08000000, "needs CREATE_NO_WINDOW")
        self.assertIs(kw["stdin"], updater.subprocess.DEVNULL)
        self.assertIn("-Update", args[-1])
        self.assertIn("starting the installer for v0.5.1",
                      (self.data / "update-launch.log").read_text(encoding="utf-8"))
        st = u.status()
        self.assertIsNone(st["pending"])
        self.assertFalse(u.busy)
        self.assertFalse(st["last_result"]["ok"])
        self.assertIn("exit code 1", st["last_result"]["error"])
        self.assertIn("Port 8787 is already in use.", st["last_result"]["error"])
        self.assertTrue((self.root / "app.previous").is_dir())

    def test_stuck_update_superseded_by_a_manual_install(self):
        self.data.mkdir(parents=True, exist_ok=True)
        (self.data / "update-state.json").write_text(json.dumps(
            {"pending": {"tag": "v0.3.9", "version": "0.3.9", "at": time.time() - 3600}}))
        st = self.make().status()   # installed: 0.4.0, newer than the stuck 0.3.9
        self.assertIsNone(st["pending"])
        self.assertTrue(st["last_result"]["ok"])

    def test_log_tail(self):
        f = Path(self.tmp.name) / "x.log"
        f.write_bytes("a\r\n\r\nb\r\nc\r\n".encode("utf-16"))
        self.assertEqual(updater._tail(f), "b | c")
        f.write_text("only header\n", encoding="utf-8")
        self.assertEqual(updater._tail(f, skip_first=True), "")
        self.assertEqual(updater._tail(Path(self.tmp.name) / "missing.log"), "")

    def test_release_whose_version_file_disagrees_is_refused(self):
        self.gh.publish("v0.7.0", version="0.6.9")  # would loop forever if installed
        u = self.make()
        u.check()
        with self.assertRaises(updater.UpdateError) as cm:
            u.apply()
        self.assertIn("contains app/VERSION 0.6.9", str(cm.exception))

    def test_unsafe_archive_is_refused(self):
        self.gh.publish("v0.8.0", extra={"../evil.txt": "x"})
        u = self.make()
        u.check()
        with self.assertRaises(updater.UpdateError):
            u.apply()
        self.assertFalse((Path(self.tmp.name) / "evil.txt").exists())

    def test_hourly_check_is_conditional(self):
        self.gh.publish("v0.4.0")
        u = self.make()
        u.check()
        u.check()
        self.assertEqual(u.state().get("etag"), '"v0.4.0"')
        self.assertEqual(u.status()["latest"]["tag"], "v0.4.0")  # kept across the 304

    def test_schedule_follows_the_mode(self):
        u = self.make()
        self.assertEqual(u.mode, "weekly")         # the default for installs that can update
        u.set_mode("off")
        u.tick()                                   # mode off: no network at all
        self.assertEqual(self.gh.requests, [])
        u.set_mode("weekly")
        u._save(last_check=time.time() - 3 * 86400)
        u.tick()                                   # checked 3 days ago: not yet
        self.assertEqual(self.gh.requests, [])
        self.gh.publish("v0.9.0")
        u._save(last_check=time.time() - 8 * 86400)
        u.tick()                                   # a week has passed: check and install
        self.assertEqual(self.version(), "0.9.0")
        u.set_mode("release")
        self.assertEqual(u.mode, "release")
        with self.assertRaises(updater.UpdateError):
            u.set_mode("hourly")

    def test_old_push_setting_reads_as_release(self):
        self.data.mkdir(parents=True)
        (self.data / "config.json").write_text(json.dumps({"updates": {"mode": "push"}}))
        self.assertEqual(self.make().mode, "release")

    def test_git_checkout_only_checks(self):
        (self.root / ".git").mkdir()
        u = updater.Updater(app_dir=self.root / "app", data_dir=self.data, log=lambda m: None,
                            api=self.gh.base + "/api", repo=REPO)
        self.assertEqual(u.kind, "git")
        self.assertEqual(u.mode, "off")
        self.assertFalse(u.status()["can_apply"])
        with self.assertRaises(updater.UpdateError):
            u.apply("v9.0.0")

    def test_admin_endpoints(self):
        self.gh.publish("v0.5.0")
        srv = server.Server(("127.0.0.1", 0), server.Store(":memory:"),
                            server.Auth("adm", self.data / "accounts.json"), False, data_dir=self.data)
        srv.updater = self.make()
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            def call(method, path, body=None):
                c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=20)
                c.request(method, path, body=json.dumps(body).encode() if body is not None else None,
                          headers={"Authorization": "Bearer adm", "Content-Type": "application/json"})
                r = c.getresponse()
                out = (r.status, json.loads(r.read() or b"null"), r.getheader("X-IOMeter-Version"))
                c.close()
                return out
            status, body, ver = call("GET", "/api/admin/updates")
            self.assertEqual((status, body["mode"], body["version"]), (200, "weekly", "0.4.0"))
            self.assertTrue(ver)
            self.assertEqual(call("POST", "/api/admin/updates", {"mode": "release"})[1]["mode"], "release")
            self.assertEqual(call("POST", "/api/admin/updates", {"mode": "nope"})[0], 409)
            status, body, _ = call("POST", "/api/admin/updates/check", {})
            self.assertTrue(body["available"])
            self.assertEqual(call("POST", "/api/admin/updates/apply", {})[0], 202)
            for _ in range(100):
                if self.version() == "0.5.0" and self.restarts:
                    break
                time.sleep(0.1)
            self.assertEqual(self.version(), "0.5.0")
        finally:
            srv.shutdown()
            srv.server_close()
            srv.store.db.close()


class FollowServerTest(unittest.TestCase):
    """A status line on another computer picks up its server's version."""

    def test_statusline_follows_server_version(self):
        new_sl = (ROOT / "app" / "statusline.py").read_text(encoding="utf-8") + "\n# v9\n"
        files = {"statusline.py": new_sl, "connect.py": (ROOT / "app" / "connect.py").read_text(encoding="utf-8"),
                 "VERSION": "9.9.9\n"}

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                self.send_response(200)
                self.send_header("X-IOMeter-Version", "9.9.9")
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

            def do_GET(self):
                name = self.path.split("/dist/", 1)[1]
                if name.startswith("mod/"):
                    body = (ROOT / "app" / name).read_bytes()
                else:
                    body = files.get(name, "").encode()
                self.send_response(200 if body else 404)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            # the status line starts `connect.py refresh` in the background, which can still
            # hold its file open on Windows when the folder is removed
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
                app = Path(tmp) / "app"
                app.mkdir()
                shutil.copy(ROOT / "app" / "statusline.py", app / "statusline.py")
                (app / "VERSION").write_text("0.3.0\n")
                env = {**os.environ, "NO_COLOR": "1", "IOMETER_TIMEOUT": "3",
                       "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}
                url = f"http://127.0.0.1:{srv.server_address[1]}"
                subprocess.run([sys.executable, str(app / "statusline.py"), "--url", url],
                               input="{}", capture_output=True, text=True, env=env, timeout=20,
                               encoding="utf-8")
                self.assertEqual((app / "VERSION").read_text(encoding="utf-8").strip(), "9.9.9")
                self.assertTrue((app / "statusline.py").read_text(encoding="utf-8").endswith("# v9\n"))
                self.assertTrue((app / "connect.py").exists())
                self.assertTrue((app / "mod" / "io-meter" / "hooks" / "register.js").exists())
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
