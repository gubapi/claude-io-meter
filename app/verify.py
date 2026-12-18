"""
Check a release package before anything uses it (stdlib only).

The release workflow (.github/workflows/release.yml) builds app.zip and install.ps1
from the commit CI approved and attests both (SLSA build provenance, signed through
GitHub's OIDC identity and Sigstore). Before an update or install unpacks anything:

  1. the downloaded bytes must match the SHA-256 GitHub lists for the release asset;
  2. GitHub must hold a build provenance attestation for that SHA-256 whose statement
     says it was built from this repository by release.yml, from main or the release
     tag, and names the file;
  3. when the GitHub CLI is available, `gh attestation verify` also checks the
     signature, the certificate and the transparency log.

Policies (config.json, "updates": {"verify": ...}):
  auto     1 and 2 always; 3 when gh is installed (the default)
  strict   1, 2 and 3: without gh the update waits, with the steps to verify by hand

Without gh, step 2 relies on GitHub's API over HTTPS, as the download itself does: it
proves GitHub recorded a release.yml build for these exact bytes, but the signature
itself isn't checked here. That catches a swapped or corrupted asset and a package
nobody built through the release workflow; `strict` (or installing gh) closes the rest.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import urlparse

WORKFLOW = ".github/workflows/release.yml"
PROVENANCE = "https://slsa.dev/provenance/v1"
POLICIES = ("auto", "strict")


class VerifyError(Exception):
    pass


def sha256_hex(blob: bytes) -> str:
    return hashlib.sha256(blob).hexdigest()


def safe_url(url: str) -> bool:
    """HTTPS, or plain HTTP to this computer only (tests, a local stand-in)."""
    u = urlparse(url or "")
    if u.scheme == "https":
        return True
    return u.scheme == "http" and (u.hostname or "") in ("127.0.0.1", "localhost", "::1")


def manual_steps(repo: str, tag: str, name: str = "app.zip") -> str:
    return (f"to check it by hand: download {name} from https://github.com/{repo}/releases/tag/{tag}, "
            f"then run: gh attestation verify {name} -R {repo} --signer-workflow {repo}/{WORKFLOW}")


# ---------------------------------------------------------------- snappy (bundle_url)
def snappy_decompress(data: bytes) -> bytes:
    """Raw (block) snappy, the encoding of GitHub's .json.sn attestation bundles."""
    pos, n, shift = 0, 0, 0
    while True:
        if pos >= len(data):
            raise VerifyError("attestation bundle is truncated")
        b = data[pos]
        pos += 1
        n |= (b & 0x7F) << shift
        if not b & 0x80:
            break
        shift += 7
        if shift > 35:
            raise VerifyError("attestation bundle has a bad length")
    if n > 64 << 20:
        raise VerifyError("attestation bundle is too large")
    out = bytearray()
    while pos < len(data):
        tag = data[pos]
        pos += 1
        kind = tag & 3
        if kind == 0:  # literal
            ln = tag >> 2
            if ln >= 60:
                extra = ln - 59
                ln = int.from_bytes(data[pos:pos + extra], "little")
                pos += extra
            ln += 1
            if pos + ln > len(data):
                raise VerifyError("attestation bundle is truncated")
            out += data[pos:pos + ln]
            pos += ln
            continue
        if kind == 1:
            ln = ((tag >> 2) & 7) + 4
            off = ((tag >> 5) << 8) | data[pos]
            pos += 1
        elif kind == 2:
            ln = (tag >> 2) + 1
            off = int.from_bytes(data[pos:pos + 2], "little")
            pos += 2
        else:
            ln = (tag >> 2) + 1
            off = int.from_bytes(data[pos:pos + 4], "little")
            pos += 4
        if off == 0 or off > len(out):
            raise VerifyError("attestation bundle is corrupt")
        for _ in range(ln):  # copies may overlap
            out.append(out[-off])
    if len(out) != n:
        raise VerifyError("attestation bundle is corrupt")
    return bytes(out)


# ---------------------------------------------------------------- statements
def bundles(att_list: dict, fetch) -> list:
    """The Sigstore bundles from GitHub's attestations API answer."""
    found = []
    for a in (att_list or {}).get("attestations") or []:
        b = a.get("bundle")
        if not b and a.get("bundle_url") and safe_url(a["bundle_url"]):
            status, _, body = fetch(a["bundle_url"])
            if status == 200 and body:
                try:
                    raw = body if body.lstrip()[:1] == b"{" else snappy_decompress(body)
                    b = json.loads(raw)
                except (ValueError, VerifyError):
                    b = None
        if isinstance(b, dict):
            found.append(b)
    return found


def statement_of(bundle: dict) -> dict:
    env = bundle.get("dsseEnvelope") or {}
    if env.get("payloadType") != "application/vnd.in-toto+json" or not env.get("signatures"):
        raise VerifyError("attestation isn't a signed in-toto statement")
    try:
        return json.loads(base64.b64decode(env.get("payload") or "", validate=False))
    except ValueError:
        raise VerifyError("attestation statement can't be read")


def check_statement(st: dict, hexdigest: str, name: str, repo: str, tag: str) -> dict:
    """What a statement must say for this asset; returns the evidence to keep."""
    if st.get("predicateType") != PROVENANCE:
        raise VerifyError("not a build provenance attestation")
    subjects = st.get("subject") or []
    if not any((s.get("digest") or {}).get("sha256") == hexdigest and s.get("name", "").split("/")[-1] == name
               for s in subjects):
        raise VerifyError("the attestation is for different bytes")
    bd = (st.get("predicate") or {}).get("buildDefinition") or {}
    wf = (bd.get("externalParameters") or {}).get("workflow") or {}
    if (wf.get("repository") or "").rstrip("/").lower() != f"https://github.com/{repo}".lower():
        raise VerifyError(f"built from another repository ({wf.get('repository') or 'none'})")
    if wf.get("path") != WORKFLOW:
        raise VerifyError(f"built by another workflow ({wf.get('path') or 'none'})")
    ref = wf.get("ref") or ""
    if ref not in ("refs/heads/main", f"refs/tags/{tag}"):
        raise VerifyError(f"built from {ref or 'an unknown ref'}, not main or {tag}")
    commit = next((d.get("digest", {}).get("gitCommit") for d in bd.get("resolvedDependencies") or []
                   if d.get("digest", {}).get("gitCommit")), None)
    run = ((st.get("predicate") or {}).get("runDetails") or {}).get("metadata", {}).get("invocationId")
    return {"commit": commit, "ref": ref, "workflow": wf.get("path"), "run": run}


# ---------------------------------------------------------------- gh
def find_gh():
    v = os.environ.get("IOMETER_GH")
    if v:
        return None if v.lower() == "none" else (v if Path(v).is_file() else None)
    return shutil.which("gh")


def gh_verify(gh: str, path: Path, repo: str, bundle: dict | None) -> tuple[bool, str]:
    args = [gh, "attestation", "verify", str(path), "--repo", repo,
            "--signer-workflow", f"{repo}/{WORKFLOW}", "--format", "json"]
    tmp = None
    if bundle:
        tmp = Path(tempfile.mkdtemp(prefix="iometer-verify-"))
        (tmp / "bundle.json").write_text(json.dumps(bundle), encoding="utf-8")
        args += ["--bundle", str(tmp / "bundle.json")]
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=120,
                           creationflags=0x08000000 if os.name == "nt" else 0)
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, f"gh didn't run ({type(e).__name__})"
    finally:
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)
    if r.returncode == 0:
        return True, "signature checked by gh"
    tail = (r.stderr or r.stdout or "").strip().splitlines()[-1:] or ["no output"]
    return False, tail[0][:200]


# ---------------------------------------------------------------- all together
def verify_asset(blob: bytes, asset: dict, repo: str, tag: str, api: str, fetch,
                 policy: str = "auto", gh=False, workdir=None) -> dict:
    """
    Raise VerifyError unless `blob` is the release asset `asset` (from the release's
    API answer) as built by release.yml. Returns the evidence to keep with the version.
    `fetch(url) -> (status, headers, body)`. `gh`: path, None for none, False to look.
    """
    name = asset.get("name") or "app.zip"
    want = str(asset.get("digest") or "")
    m = re.fullmatch(r"sha256:([0-9a-f]{64})", want)
    if not m:
        raise VerifyError(f"the release doesn't list a SHA-256 for {name}")
    got = sha256_hex(blob)
    if got != m.group(1):
        raise VerifyError(f"{name} doesn't match the SHA-256 GitHub lists for it")
    status, _, body = fetch(f"{api}/repos/{repo}/attestations/sha256:{got}")
    if status != 200 or not body:
        raise VerifyError(f"GitHub has no build attestation for this {name}")
    try:
        found = bundles(json.loads(body), fetch)
    except ValueError:
        raise VerifyError("GitHub's attestation answer can't be read")
    evidence, chosen, reasons = None, None, []
    for b in found:
        try:
            evidence = check_statement(statement_of(b), got, name, repo, tag)
            chosen = b
            break
        except VerifyError as e:
            reasons.append(str(e))
    if not evidence:
        why = reasons[0] if reasons else "none could be read"
        raise VerifyError(f"no attestation for this {name} came from {repo}'s release workflow ({why})")
    evidence.update({"tag": tag, "asset": name, "sha256": got, "policy": policy,
                     "signature": "not checked (gh not available)"})
    gh = find_gh() if gh is False else gh
    if gh:
        work = Path(workdir or tempfile.mkdtemp(prefix="iometer-verify-"))
        f = work / name
        f.write_bytes(blob)
        try:
            ok, detail = gh_verify(gh, f, repo, chosen)
        finally:
            if not workdir:
                shutil.rmtree(work, ignore_errors=True)
        if not ok:
            raise VerifyError(f"gh attestation verify rejected {name}: {detail}")
        evidence["signature"] = detail
    elif policy == "strict":
        raise VerifyError(f"strict verification needs the GitHub CLI (gh); {manual_steps(repo, tag, name)}")
    return evidence
