"""
A stand-in for GitHub's release API, release downloads and attestations API, so
tests and CI can run a real verified install or self-update without GitHub:

    python tools/fake_release.py --port 8899 --version 9.9.9 [--tamper | --no-attestation | --wrong-workflow]

Then point the server or the installer at it with
    IOMETER_UPDATE_API=http://127.0.0.1:8899/api
    IOMETER_GH=none        (its attestations aren't really signed, so keep gh out of it)

It serves this checkout packaged by tools/package.py and relabelled with --version.
--tamper serves bytes that don't match the listed SHA-256; --no-attestation has no
attestation for them; --wrong-workflow attests them as built by another workflow.
"""
import argparse
import base64
import hashlib
import json
import re
import sys
import tempfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ".github/workflows/release.yml"


def statement(hexdigest, name, repo, ref="refs/heads/main", workflow=WORKFLOW, commit="0" * 40):
    return {
        "_type": "https://in-toto.io/Statement/v1",
        "subject": [{"name": name, "digest": {"sha256": hexdigest}}],
        "predicateType": "https://slsa.dev/provenance/v1",
        "predicate": {
            "buildDefinition": {
                "buildType": "https://actions.github.io/buildtypes/workflow/v1",
                "externalParameters": {"workflow": {"ref": ref, "repository": f"https://github.com/{repo}",
                                                    "path": workflow}},
                "resolvedDependencies": [{"uri": f"git+https://github.com/{repo}@{ref}",
                                          "digest": {"gitCommit": commit}}]},
            "runDetails": {"builder": {"id": f"https://github.com/{repo}/{workflow}@{ref}"},
                           "metadata": {"invocationId": f"https://github.com/{repo}/actions/runs/1/attempts/1"}}},
    }


def bundle(stmt):
    """Shaped like a Sigstore bundle; the signature is a placeholder (not verifiable)."""
    return {"mediaType": "application/vnd.dev.sigstore.bundle.v0.3+json",
            "verificationMaterial": {"note": "fake, for tests"},
            "dsseEnvelope": {"payload": base64.b64encode(json.dumps(stmt).encode()).decode(),
                             "payloadType": "application/vnd.in-toto+json",
                             "signatures": [{"sig": base64.b64encode(b"fake").decode()}]}}


def snappy_literal(data: bytes) -> bytes:
    """Raw snappy made of literals only: enough to exercise a decoder."""
    n, out = len(data), bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        out.append(b | (0x80 if n else 0))
        if not n:
            break
    for i in range(0, len(data), 65536):
        chunk = data[i:i + 65536]
        ln = len(chunk) - 1
        if ln < 60:
            out.append(ln << 2)
        elif ln < 256:
            out += bytes([60 << 2, ln])
        else:
            out += bytes([61 << 2]) + ln.to_bytes(2, "little")
        out += chunk
    return bytes(out)


class Release:
    """One fake release and how it misbehaves."""

    def __init__(self, tag, assets, tamper=False, attest=True, workflow=WORKFLOW, ref=None,
                 via_url=False):
        self.tag, self.assets = tag, assets          # name -> bytes
        self.tamper, self.attest, self.workflow = tamper, attest, workflow
        self.ref, self.via_url = ref, via_url
        self.digests = {hashlib.sha256(b).hexdigest(): n for n, b in assets.items()}

    def api(self, base):
        return {"tag_name": self.tag, "name": f"Release {self.tag}", "body": f"Notes for {self.tag}",
                "published_at": "2026-12-17T00:00:00Z",
                "html_url": f"https://example.invalid/releases/{self.tag}",
                "assets": [{"name": n, "size": len(b),
                            "digest": "sha256:" + hashlib.sha256(b).hexdigest(),
                            "browser_download_url": f"{base}/download/{self.tag}/{n}"}
                           for n, b in self.assets.items()]}

    def body(self, name):
        b = self.assets.get(name)
        return (b + b"\0") if (b is not None and self.tamper) else b

    def attestations(self, base, repo, hexdigest):
        name = self.digests.get(hexdigest)
        if not name or not self.attest:
            return None
        if self.via_url:
            return {"attestations": [{"repository_id": 1, "bundle_url": f"{base}/bundles/{hexdigest}.json.sn"}]}
        return {"attestations": [{"repository_id": 1, "bundle": self.bundle(repo, hexdigest)}]}

    def bundle(self, repo, hexdigest):
        return bundle(statement(hexdigest, self.digests[hexdigest], repo,
                                ref=self.ref or "refs/heads/main", workflow=self.workflow))


def handler(get_release, log=None, record=None):
    """A request handler serving get_release() (a Release or None)."""

    class H(BaseHTTPRequestHandler):
        def log_message(self, fmt, *a):
            if log:
                log("fake-release: " + fmt % a)

        def _send(self, code, body=b"{}", ctype="application/json", headers=None):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if record is not None:
                record.append(self.path)
            rel = get_release()
            base = f"http://{self.headers.get('Host')}"
            p = self.path
            m = re.fullmatch(r"/api/repos/([^/]+/[^/]+)/(releases/latest|releases/tags/([^/]+)|attestations/sha256:([0-9a-f]{64}))", p)
            if m and rel:
                repo, what, tag, hexd = m.groups()
                if what == "releases/latest" or tag == rel.tag:
                    etag = f'"{rel.tag}"'
                    if what == "releases/latest" and self.headers.get("If-None-Match") == etag:
                        return self._send(304, b"")
                    return self._send(200, json.dumps(rel.api(base)).encode(), headers={"ETag": etag})
                if hexd:
                    att = rel.attestations(base, repo, hexd)
                    if att:
                        self.server.repo_seen = repo
                        return self._send(200, json.dumps(att).encode())
            m = re.fullmatch(r"/download/([^/]+)/([^/]+)", p)
            if m and rel and m.group(1) == rel.tag and rel.body(m.group(2)) is not None:
                return self._send(200, rel.body(m.group(2)), "application/octet-stream")
            m = re.fullmatch(r"/bundles/([0-9a-f]{64})\.json\.sn", p)
            if m and rel and m.group(1) in rel.digests:
                repo = getattr(self.server, "repo_seen", "gubapi/claude-io-meter")
                return self._send(200, snappy_literal(json.dumps(rel.bundle(repo, m.group(1))).encode()),
                                  "application/octet-stream")
            self._send(404, b'{"message":"Not Found"}')

    return H


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8899)
    ap.add_argument("--version", default="9.9.9")
    ap.add_argument("--tamper", action="store_true")
    ap.add_argument("--no-attestation", action="store_true")
    ap.add_argument("--wrong-workflow", action="store_true")
    args = ap.parse_args()
    sys.path.insert(0, str(ROOT / "tools"))
    import package
    out = Path(tempfile.mkdtemp(prefix="fake-release-"))
    package.build(out, relabel=args.version)
    tag = "v" + args.version
    rel = Release(tag, {n: (out / n).read_bytes() for n in ("app.zip", "install.ps1")},
                  tamper=args.tamper, attest=not args.no_attestation,
                  workflow=".github/workflows/other.yml" if args.wrong_workflow else WORKFLOW)
    srv = ThreadingHTTPServer(("127.0.0.1", args.port), handler(lambda: rel, log=lambda m: print(m, flush=True)))
    mode = "tampered" if args.tamper else "no attestation" if args.no_attestation else \
        "wrong workflow" if args.wrong_workflow else "good"
    print(f"fake release {tag} ({mode}) on http://127.0.0.1:{args.port}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
