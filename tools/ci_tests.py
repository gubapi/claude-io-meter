"""Run the test suite; on CI, also report each failure as a GitHub annotation."""
import os
import sys
import unittest


def annotate(title, text):
    text = text.strip()[-3500:].replace("%", "%25").replace("\r", "").replace("\n", "%0A")
    print(f"::error title={title}::{text}")


def main():
    os.environ.setdefault("IOMETER_CLAUDE", "none")  # tests never run a real `claude`
    os.environ.setdefault("IOMETER_GH", "none")      # ...nor a real `gh` (fake attestations)
    suite = unittest.defaultTestLoader.discover("tests")
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if os.environ.get("GITHUB_ACTIONS"):
        for test, tb in result.failures + result.errors:
            annotate(f"{test.id()} ({sys.platform})", tb)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
