"""The release package (tools/package.py): complete, reproducible, labelled right."""
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "app"))
sys.path.insert(0, str(ROOT / "tools"))

import package  # noqa: E402
import updater  # noqa: E402


def in_git() -> bool:
    if not shutil.which("git"):
        return False
    r = subprocess.run(["git", "rev-parse", "--is-inside-work-tree"], cwd=ROOT, capture_output=True)
    return r.returncode == 0


@unittest.skipUnless(in_git(), "needs a git checkout")
class PackageTest(unittest.TestCase):
    def test_complete_reproducible_and_labelled(self):
        with tempfile.TemporaryDirectory() as tmp:
            a, b = Path(tmp) / "a", Path(tmp) / "b"
            res = package.build(a, relabel="9.9.9")
            package.build(b, relabel="9.9.9")
            self.assertEqual((a / "app.zip").read_bytes(), (b / "app.zip").read_bytes())
            self.assertEqual((a / "install.ps1").read_bytes(), (ROOT / "install" / "install.ps1").read_bytes())
            sums = (a / "SHA256SUMS").read_text(encoding="ascii")
            self.assertIn(f"{res['sha256']['app.zip']}  app.zip", sums)
            with zipfile.ZipFile(a / "app.zip") as z:
                names = set(z.namelist())
                top = res["top"]
                self.assertEqual(top, "claude-io-meter-v9.9.9")
                for f in updater.REQUIRED + ("app/verify.py", "LICENSE", "README.md"):
                    self.assertIn(f"{top}/{f}", names)
                self.assertEqual(z.read(f"{top}/app/VERSION").decode().strip(), "9.9.9")
                self.assertFalse(any("/tests/" in n and not n.startswith(f"{top}/app/mod/") for n in names))
                self.assertFalse(any(n.endswith((".db", "accounts.json")) for n in names))


if __name__ == "__main__":
    unittest.main()
