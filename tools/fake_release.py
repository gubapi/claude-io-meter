"""
A stand-in for GitHub's release API and tag archives, so CI can run a real
self-update: the installed server checks this instead of GitHub, downloads a
zip of this checkout labelled with a new version, and installs it.

    python tools/fake_release.py --port 8899 --version 9.9.9

Then start the server with
    IOMETER_UPDATE_API=http://127.0.0.1:8899/api
    IOMETER_UPDATE_DOWNLOAD=http://127.0.0.1:8899/codeload
"""
import argparse
import io
import json
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def build_zip(version: str) -> bytes:
    buf = io.BytesIO()
    top = f"claude-io-meter-{version}/"
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for sub in ("app", "install"):
            for f in sorted((ROOT / sub).rglob("*")):
                if not f.is_file() or "__pycache__" in f.parts or f.suffix in (".db", ".log", ".pyc"):
                    continue
                rel = f.relative_to(ROOT).as_posix()
                data = f.read_bytes()
                if rel == "app/VERSION":
                    data = (version + "\n").encode()
                z.writestr(top + rel, data)
        z.writestr(top + "README.md", "fake release for CI\n")
    return buf.getvalue()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8899)
    ap.add_argument("--version", default="9.9.9")
    args = ap.parse_args()
    tag = "v" + args.version
    blob = build_zip(args.version)
    release = json.dumps({"tag_name": tag, "name": tag, "body": "CI self-update test",
                          "published_at": "2026-12-17T00:00:00Z",
                          "html_url": "https://example.invalid/" + tag}).encode()

    class H(BaseHTTPRequestHandler):
        def log_message(self, fmt, *a):
            print("fake-release:", fmt % a, flush=True)

        def _send(self, code, body, ctype):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path.startswith("/api/repos/") and self.path.endswith("/releases/latest"):
                self._send(200, release, "application/json")
            elif self.path.startswith("/codeload/") and self.path.endswith("/zip/refs/tags/" + tag):
                self._send(200, blob, "application/zip")
            else:
                self._send(404, b"{}", "application/json")

    print(f"fake release {tag} on http://127.0.0.1:{args.port} ({len(blob)} byte zip)", flush=True)
    ThreadingHTTPServer(("127.0.0.1", args.port), H).serve_forever()


if __name__ == "__main__":
    main()
