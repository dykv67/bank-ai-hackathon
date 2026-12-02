"""Run unittest with sanitized GitHub annotations for inaccessible runner logs."""
import os
import sys
import unittest
from pathlib import Path


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    suite = unittest.defaultTestLoader.discover(str(Path(__file__).parent))
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    for category, cases in (("Test failure", result.failures), ("Test error", result.errors)):
        for test, _ in cases:
            print(f"::error title={category}::{getattr(test, 'test_case', test).id()}")
    if not result.wasSuccessful() and os.environ.get("BANK_TEST_DIAGNOSTICS"):
        for path in sorted(Path(os.environ["BANK_TEST_DIAGNOSTICS"]).glob("*.log")):
            for line in path.read_text(encoding="utf-8").splitlines()[:3]:
                print(f"::notice title=Sanitized service traceback::{line}")
    raise SystemExit(not result.wasSuccessful())
