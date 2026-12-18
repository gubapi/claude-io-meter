"""
Build the release package: app.zip (app/, install/, README, LICENSE, CHANGELOG from
the files git tracks at HEAD) and install.ps1, plus SHA256SUMS.

    python tools/package.py --out dist            # version from app/VERSION
    python tools/package.py --out dist --relabel 9.9.9   # CI only: fake release

The zip is reproducible: same commit, same bytes (fixed timestamps and order), so
anyone can rebuild it from the tag and compare the SHA-256 with the release's.
The release workflow attests app.zip and install.ps1 (build provenance), and the
installer and the updater check that attestation before using either.
"""
import argparse
import hashlib
import subprocess
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INCLUDE = ("app", "install", "README.md", "LICENSE", "CHANGELOG.md")
STAMP = (2020, 1, 1, 0, 0, 0)


def tracked() -> list:
    out = subprocess.run(["git", "ls-files", "-z", "--", *INCLUDE], cwd=ROOT, check=True,
                         capture_output=True).stdout
    return sorted(p for p in out.decode("utf-8").split("\0") if p)


def build(out: Path, relabel=None) -> dict:
    version = relabel or (ROOT / "app" / "VERSION").read_text(encoding="utf-8").strip()
    top = f"claude-io-meter-v{version}/"
    out.mkdir(parents=True, exist_ok=True)
    zpath = out / "app.zip"
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for rel in tracked():
            data = (ROOT / rel).read_bytes()
            if rel == "app/VERSION":
                data = (version + "\n").encode()
            info = zipfile.ZipInfo(top + rel, date_time=STAMP)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            z.writestr(info, data)
    (out / "install.ps1").write_bytes((ROOT / "install" / "install.ps1").read_bytes())
    sums = {n: hashlib.sha256((out / n).read_bytes()).hexdigest() for n in ("app.zip", "install.ps1")}
    (out / "SHA256SUMS").write_text("".join(f"{h}  {n}\n" for n, h in sums.items()), encoding="ascii")
    return {"version": version, "top": top.rstrip("/"), "sha256": sums}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="dist")
    ap.add_argument("--relabel", help="write this version into app/VERSION (CI's fake release)")
    args = ap.parse_args()
    res = build(Path(args.out), args.relabel)
    for n, h in res["sha256"].items():
        print(f"{h}  {n}")
    print(f"v{res['version']} packaged in {args.out}")


if __name__ == "__main__":
    main()
