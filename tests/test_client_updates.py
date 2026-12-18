"""
Computers connected to another server (H3): the server only says which version it
runs; code comes from the GitHub release, verified, in a process of its own.
GitHub is faked (tools/fake_release.py); nothing here talks to the real one.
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
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
os.environ.setdefault("IOMETER_CLAUDE", "none")
sys.path.insert(0, str(ROOT / "app"))
sys.path.insert(0, str(ROOT / "tools"))

import connect  # noqa: E402
import fake_release  # noqa: E402
import server  # noqa: E402

REPO = "gubapi/claude-io-meter"


def client_zip(version, marker="", broken=False):
    """An app.zip like tools/package.py builds, with a marker in statusline.py."""
    buf = io.BytesIO()
    top = f"claude-io-meter-v{version}/"
    with zipfile.ZipFile(buf, "w") as z:
        for f in connect.CLIENT_FILES:
            data = (ROOT / "app" / f).read_bytes()
            if f == "VERSION":
                data = (version + "\n").encode()
            if f == "statusline.py":
                data += f"\n# {marker or version}\n".encode()
                if broken:
                    data += b"def oops(:\n"
            z.writestr(top + "app/" + f, data)
        z.writestr(top + "app/server.py", "# the server: not for clients\n")
        for f in ("install.ps1", "uninstall.ps1"):
            z.writestr(top + "install/" + f, f"# {f} {version}\n")
    return buf.getvalue()


class FakeGitHub:
    def __init__(self):
        self.rel = None
        self.requests = []
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), fake_release.handler(lambda: self.rel,
                                                                              record=self.requests))
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def publish(self, version, **kw):
        zkw = {k: kw.pop(k) for k in ("marker", "broken") if k in kw}
        self.rel = fake_release.Release("v" + version, {"app.zip": client_zip(version, **zkw)}, **kw)

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


class ClientUpdateTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.gh = FakeGitHub()

    @classmethod
    def tearDownClass(cls):
        cls.gh.close()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.tmp.name) / "claude-io-meter"
        self.app = self.root / "app"
        self.data = self.root / "data"
        self.app.mkdir(parents=True)
        for f in connect.CLIENT_FILES:
            (self.app / f).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT / "app" / f, self.app / f)
        (self.app / "VERSION").write_text("0.3.0\n")
        self.gh.requests.clear()
        self.gh.rel = None
        self.env = mock.patch.dict(os.environ, {
            "IOMETER_UPDATE_API": self.gh.base + "/api", "IOMETER_REPO": REPO, "IOMETER_GH": "none",
            "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1", "HOME": str(Path(self.tmp.name) / "home"),
            "USERPROFILE": str(Path(self.tmp.name) / "home")})
        self.env.start()
        self.here = mock.patch.object(connect, "HERE", self.app)
        self.here.start()

    def tearDown(self):
        self.here.stop()
        self.env.stop()
        self.tmp.cleanup()

    def version(self):
        return (self.app / "VERSION").read_text().strip()

    def snapshot(self):
        return {str(p.relative_to(self.root)): p.read_bytes() for p in self.root.rglob("*")
                if p.is_file() and "data" not in p.relative_to(self.root).parts}

    def assert_unchanged(self, before, words, fn):
        with self.assertRaises(connect.ConnectError) as cm:
            fn()
        self.assertIn(words, str(cm.exception))
        self.assertEqual(self.snapshot(), before)
        self.assertFalse((self.root / "app.previous-client").exists())
        return str(cm.exception)

    # ---- connect.py self-update ---------------------------------------------
    def test_update_is_verified_applied_once_and_keeps_a_way_back(self):
        self.gh.publish("9.9.9")
        res = connect.self_update(self.data, "9.9.9")
        self.assertTrue(res["changed"])
        self.assertEqual(self.version(), "9.9.9")
        self.assertTrue((self.app / "statusline.py").read_text().endswith("# 9.9.9\n"))
        self.assertFalse((self.app / "server.py").exists())  # client files only
        ev = json.loads((self.app / "RELEASE.json").read_text())
        self.assertEqual((ev["tag"], ev["by"]), ("v9.9.9", "client"))
        prev = self.root / "app.previous-client"
        self.assertEqual((prev / "VERSION").read_text().strip(), "0.3.0")
        st = json.loads((self.data / "client-update.json").read_text())
        self.assertEqual((st["installed"], st["ok"]), ("9.9.9", True))
        # the same version again: nothing downloaded, nothing changed
        n = len(self.gh.requests)
        self.assertFalse(connect.self_update(self.data, "9.9.9")["changed"])
        self.assertEqual(self.gh.requests[n:], [])

    def test_tampered_or_unattested_package_changes_nothing(self):
        before = self.snapshot()
        for kw, words in (({"tamper": True}, "SHA-256"), ({"attest": False}, "no build attestation"),
                          ({"workflow": ".github/workflows/x.yml"}, "another workflow")):
            with self.subTest(**kw):
                self.gh.publish("9.9.9", **kw)
                self.assert_unchanged(before, words, lambda: connect.self_update(self.data, "9.9.9"))
        st = json.loads((self.data / "client-update.json").read_text())
        self.assertFalse(st["ok"])

    def test_broken_package_or_no_github_changes_nothing(self):
        before = self.snapshot()
        self.gh.publish("9.9.9", broken=True)
        self.assert_unchanged(before, "doesn't compile", lambda: connect.self_update(self.data, "9.9.9"))
        with mock.patch.dict(os.environ, {"IOMETER_UPDATE_API": "http://127.0.0.1:9/api"}):
            self.assert_unchanged(before, "couldn't reach GitHub", lambda: connect.self_update(self.data, "9.9.9"))
        self.gh.rel = None
        self.assert_unchanged(before, "no release", lambda: connect.self_update(self.data, "9.9.9"))

    def test_the_server_computer_and_git_checkouts_are_left_alone(self):
        (self.app / "server.py").write_text("# server\n")
        with self.assertRaises(connect.ConnectError) as cm:
            connect.self_update(self.data, "9.9.9")
        self.assertIn("updates itself", str(cm.exception))
        (self.app / "server.py").unlink()
        (self.root / ".git").mkdir()
        with self.assertRaises(connect.ConnectError):
            connect.self_update(self.data, "9.9.9")
        self.assertEqual(self.version(), "0.3.0")

    def test_windows_scripts_next_to_app_follow_along(self):
        for f in ("install.ps1", "uninstall.ps1"):
            (self.root / f).write_text("# old\n")
        self.gh.publish("9.9.9")
        connect.self_update(self.data, "9.9.9")
        self.assertEqual((self.root / "uninstall.ps1").read_text(), "# uninstall.ps1 9.9.9\n")

    def test_setup_falls_back_to_the_latest_release(self):
        self.gh.publish("9.9.9")
        res = connect.install_client(self.app, "v0.6.9-dev", fallback_latest=True)
        self.assertEqual(res["version"], "9.9.9")
        with self.assertRaises(connect.ConnectError):  # self-update asks for an exact version
            connect.install_client(self.app, "v0.6.9")

    def test_preferences(self):
        self.assertEqual(connect.client_prefs(self.data), {"updates": "auto", "verify": "auto"})
        connect.set_client_prefs(self.data, "manual", "strict")
        self.assertEqual(connect.client_prefs(self.data), {"updates": "manual", "verify": "strict"})
        self.gh.publish("9.9.9")
        before = self.snapshot()
        self.assert_unchanged(before, "needs the GitHub CLI", lambda: connect.self_update(self.data, "9.9.9"))
        with self.assertRaises(connect.ConnectError):
            connect.set_client_prefs(self.data, "sometimes")


class StatusLineAnnounceTest(unittest.TestCase):
    """statusline.py never downloads code; it hands off to `connect.py self-update`."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.app = Path(self.tmp.name) / "claude-io-meter" / "app"
        self.data = self.app.parent / "data"
        self.app.mkdir(parents=True)
        shutil.copy(ROOT / "app" / "statusline.py", self.app / "statusline.py")
        (self.app / "VERSION").write_text("0.3.0\n")
        self.calls = self.app.parent / "calls.txt"
        # a stand-in for connect.py that records how it was started
        (self.app / "connect.py").write_text(
            "import sys, pathlib\n"
            f"pathlib.Path({str(self.calls)!r}).open('a').write(' '.join(sys.argv[1:]) + '\\n')\n")
        self.gets = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                self.send_response(200)
                self.send_header("X-IOMeter-Version", outer.server_version)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

            def do_GET(self):  # what an older client would have fetched
                outer.gets.append(self.path)
                body = b"# code from the server\n"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.server_version = "9.9.9"

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.tmp.cleanup()

    def run_line(self):
        env = {**os.environ, "NO_COLOR": "1", "IOMETER_TIMEOUT": "3", "NO_PROXY": "127.0.0.1",
               "no_proxy": "127.0.0.1"}
        r = subprocess.run([sys.executable, str(self.app / "statusline.py"), "--url",
                            f"http://127.0.0.1:{self.srv.server_address[1]}"],
                           input="{}", capture_output=True, text=True, env=env, timeout=20, encoding="utf-8")
        return r.stdout

    def wait_calls(self, n):
        for _ in range(100):
            lines = self.calls.read_text().splitlines() if self.calls.exists() else []
            if len(lines) >= n:
                return lines
            time.sleep(0.05)
        return self.calls.read_text().splitlines() if self.calls.exists() else []

    def test_newer_server_starts_a_verified_update_and_takes_no_code(self):
        sl = (self.app / "statusline.py").read_bytes()
        self.run_line()
        lines = self.wait_calls(1)
        self.assertEqual(len(lines), 1)
        tail = " self-update --version 9.9.9"
        self.assertTrue(lines[0].startswith("--data-dir ") and lines[0].endswith(tail), lines)
        # Windows may name the same folder by its short (8.3) path
        self.assertEqual(Path(lines[0][len("--data-dir "):-len(tail)]).resolve(), self.data.resolve())
        self.assertEqual(self.gets, [])
        self.assertEqual((self.app / "statusline.py").read_bytes(), sl)
        self.assertEqual((self.app / "VERSION").read_text().strip(), "0.3.0")
        st = json.loads((self.data / "client-update.json").read_text())
        self.assertEqual(st["available"], "9.9.9")
        # within 6 hours: no second attempt
        self.run_line()
        time.sleep(0.5)
        self.assertEqual(len(self.wait_calls(1)), 1)

    def test_same_or_older_server_does_nothing(self):
        for v in ("0.3.0", "0.2.9", "dev"):
            self.server_version = v
            self.run_line()
        time.sleep(0.5)
        self.assertFalse(self.calls.exists())
        self.assertFalse((self.data / "client-update.json").exists())

    def test_manual_mode_only_shows_the_version(self):
        self.data.mkdir(parents=True)
        (self.data / "client-updates.json").write_text(json.dumps({"updates": "manual"}))
        self.run_line()
        time.sleep(0.5)
        self.assertFalse(self.calls.exists())
        self.assertIn("update 9.9.9", self.run_line())

    def test_the_server_computer_never_updates_this_way(self):
        (self.app / "server.py").write_text("# server\n")
        self.run_line()
        time.sleep(0.5)
        self.assertFalse(self.calls.exists())


@unittest.skipIf(os.name == "nt" or not shutil.which("sh"), "runs the Unix setup script")
class ConnectScriptTest(unittest.TestCase):
    """The .sh connect command, end to end: client from (fake) GitHub, data to the server."""

    def test_unix_connect_script(self):
        gh = FakeGitHub()
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        t = Path(tmp.name)
        home = t / "home"
        home.mkdir()
        auth = server.Auth("", t / "accounts.json")
        srv = server.Server(("127.0.0.1", 0), server.Store(str(t / "t.db")), auth, False, data_dir=t / "data")
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            gh.publish(server.VERSION)
            port = srv.server_address[1]
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            c.request("POST", "/api/admin/accounts", body=json.dumps({"name": "lab"}),
                      headers={"Content-Type": "application/json"})
            body = json.loads(c.getresponse().read())
            admin = body["admin_token"]
            code = body["link"]["unix"].split("/connect/")[1].split(".sh")[0]
            c.request("GET", f"/connect/{code}.sh")
            script = c.getresponse().read().decode()
            c.close()
            env = {**os.environ, "HOME": str(home), "XDG_DATA_HOME": str(t / "xdg"),
                   "IOMETER_UPDATE_API": gh.base + "/api", "IOMETER_GH": "none",
                   "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1", "IOMETER_CLAUDE": "none"}
            env.pop("CLAUDE_CONFIG_DIR", None)
            r = subprocess.run(["sh", "-s"], input=script, capture_output=True, text=True, env=env, timeout=120)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("from GitHub (verified", r.stdout)
            app = t / "xdg" / "claude-io-meter" / "app"
            self.assertTrue((app / "statusline.py").read_text().endswith(f"# {server.VERSION}\n"))
            self.assertEqual(json.loads((app / "RELEASE.json").read_text())["by"], "client")
            settings = json.loads((home / ".claude" / "settings.json").read_text())
            self.assertIn(str(app / "statusline.py"), settings["statusLine"]["command"])
            self.assertNotIn(admin, json.dumps(settings))
            self.assertFalse(any("/dist/" in p for p in gh.requests))
            # a tampered release stops the setup before anything is installed
            shutil.rmtree(t / "xdg")
            gh.publish(server.VERSION, tamper=True)
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            c.request("POST", "/api/admin/accounts/lab/link", body="{}",
                      headers={"Content-Type": "application/json", "Authorization": f"Bearer {admin}"})
            code = json.loads(c.getresponse().read())["link"]["unix"].split("/connect/")[1].split(".sh")[0]
            c.request("GET", f"/connect/{code}.sh")
            script = c.getresponse().read().decode()
            c.close()
            r = subprocess.run(["sh", "-s"], input=script, capture_output=True, text=True, env=env, timeout=120)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("SHA-256", r.stderr)
            self.assertFalse((t / "xdg" / "claude-io-meter" / "app" / "connect.py").exists())
        finally:
            srv.shutdown()
            srv.server_close()
            srv.store.db.close()
            gh.close()
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
