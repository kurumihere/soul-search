"""Run unittest discovery and save a machine-readable report even on failure."""

import json
import unittest
from pathlib import Path


def main():
    suite = unittest.defaultTestLoader.discover("tests")
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    failures = [test.id() for test, _ in result.failures + result.errors]
    failures.extend(test.id() for test in result.unexpectedSuccesses)
    skipped = len(result.skipped) + len(result.expectedFailures)
    report = {
        "passed": max(0, result.testsRun - skipped - len(failures)),
        "failed": len(failures),
        "skipped": skipped,
        "failures": failures,
    }
    Path("results.json").write_text(json.dumps(report))
    return result.testsRun > skipped and result.wasSuccessful()


if __name__ == "__main__":
    raise SystemExit(0 if main() else 1)
