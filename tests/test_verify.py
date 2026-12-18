"""The release package checks in app/verify.py (no network: GitHub is faked)."""
import hashlib
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "app"))
sys.path.insert(0, str(ROOT / "tools"))

import fake_release  # noqa: E402
import verify  # noqa: E402

REPO = "gubapi/claude-io-meter"


class SnappyTest(unittest.TestCase):
    def test_literals_and_copies(self):
        # "abcd", then a 12-byte copy 4 back (overlapping), then "X"
        data = bytes([17, 0x0C]) + b"abcd" + bytes([0x2E, 4, 0]) + bytes([0x00]) + b"X"
        self.assertEqual(verify.snappy_decompress(data), b"abcdabcdabcdabcdX")
        # a one-byte-offset copy: len 5, offset 1
        data = bytes([6, 0x00]) + b"z" + bytes([((5 - 4) << 2) | 1, 1])
        self.assertEqual(verify.snappy_decompress(data), b"zzzzzz")

    def test_round_trip_and_long_literals(self):
        for size in (0, 1, 59, 60, 61, 255, 256, 300, 70000):
            blob = bytes(i % 251 for i in range(size))
            self.assertEqual(verify.snappy_decompress(fake_release.snappy_literal(blob)), blob)

    def test_corrupt_input_is_rejected(self):
        for bad in (b"", bytes([5, 0x0C]) + b"ab", bytes([4, 0x2E, 9, 0]), bytes([3, 0x08]) + b"abc" + b"x"):
            with self.subTest(bad=bad):
                with self.assertRaises(verify.VerifyError):
                    verify.snappy_decompress(bad)


class StatementTest(unittest.TestCase):
    hexd = "ab" * 32

    def check(self, **kw):
        st = fake_release.statement(self.hexd, "app.zip", REPO, **kw)
        return verify.check_statement(st, self.hexd, "app.zip", REPO, "v1.2.3")

    def test_good_statement(self):
        ev = self.check(commit="c" * 40)
        self.assertEqual((ev["commit"], ev["ref"], ev["workflow"]),
                         ("c" * 40, "refs/heads/main", ".github/workflows/release.yml"))
        self.assertEqual(self.check(ref="refs/tags/v1.2.3")["ref"], "refs/tags/v1.2.3")

    def test_what_is_refused(self):
        cases = {
            "another repository": lambda: verify.check_statement(
                fake_release.statement(self.hexd, "app.zip", "someone/fork"), self.hexd, "app.zip", REPO, "v1.2.3"),
            "another workflow": lambda: self.check(workflow=".github/workflows/ci.yml"),
            "not main or v1.2.3": lambda: self.check(ref="refs/tags/v9.9.9"),
            "different bytes": lambda: verify.check_statement(
                fake_release.statement("cd" * 32, "app.zip", REPO), self.hexd, "app.zip", REPO, "v1.2.3"),
            "for different bytes ": lambda: verify.check_statement(
                fake_release.statement(self.hexd, "install.ps1", REPO), self.hexd, "app.zip", REPO, "v1.2.3"),
        }
        for words, fn in cases.items():
            with self.subTest(words=words):
                with self.assertRaises(verify.VerifyError) as cm:
                    fn()
                self.assertIn(words.strip(), str(cm.exception))

    def test_unsigned_envelope_is_refused(self):
        b = fake_release.bundle(fake_release.statement(self.hexd, "app.zip", REPO))
        b["dsseEnvelope"]["signatures"] = []
        with self.assertRaises(verify.VerifyError):
            verify.statement_of(b)


class VerifyAssetTest(unittest.TestCase):
    def setUp(self):
        self.blob = b"PK fake package"
        self.hexd = hashlib.sha256(self.blob).hexdigest()
        self.asset = {"name": "app.zip", "digest": "sha256:" + self.hexd}
        self.answers = {}

    def fetch(self, url):
        if url in self.answers:
            return 200, {}, self.answers[url]
        return 404, {}, b""

    def attest(self, repo=REPO):
        st = fake_release.statement(self.hexd, "app.zip", repo)
        self.answers[f"https://api/repos/{REPO}/attestations/sha256:{self.hexd}"] = json.dumps(
            {"attestations": [{"bundle": fake_release.bundle(st)}]}).encode()

    def run_it(self, **kw):
        return verify.verify_asset(self.blob, self.asset, REPO, "v1.0.0", "https://api", self.fetch,
                                   gh=None, **kw)

    def test_accepts_a_matching_attested_package(self):
        self.attest()
        ev = self.run_it()
        self.assertEqual(ev["sha256"], self.hexd)
        self.assertIn("not checked", ev["signature"])

    def test_needs_a_listed_digest(self):
        self.attest()
        self.asset.pop("digest")
        with self.assertRaises(verify.VerifyError) as cm:
            self.run_it()
        self.assertIn("doesn't list a SHA-256", str(cm.exception))

    def test_fork_attestation_is_refused(self):
        self.attest(repo="someone/fork")
        with self.assertRaises(verify.VerifyError) as cm:
            self.run_it()
        self.assertIn("another repository", str(cm.exception))

    def test_strict_needs_gh_and_says_how_to_check_by_hand(self):
        self.attest()
        with self.assertRaises(verify.VerifyError) as cm:
            self.run_it(policy="strict")
        self.assertIn(f"gh attestation verify app.zip -R {REPO}", str(cm.exception))

    def test_bundle_url_must_be_https(self):
        self.answers[f"https://api/repos/{REPO}/attestations/sha256:{self.hexd}"] = json.dumps(
            {"attestations": [{"bundle_url": "http://example.com/b.json.sn"}]}).encode()
        with self.assertRaises(verify.VerifyError):
            self.run_it()


if __name__ == "__main__":
    unittest.main()
