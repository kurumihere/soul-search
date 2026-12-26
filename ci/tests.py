"""Run unittest discovery with a non-empty suite and a GitHub job summary."""

import os
import unittest
from pathlib import Path


def main():
    suite = unittest.defaultTestLoader.discover("tests")
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if summary := os.getenv("GITHUB_STEP_SUMMARY"):
        with Path(summary).open("a") as out:
            print("### Python tests", file=out)
            print(
                f"Ran {result.testsRun}, failed {len(result.failures)}, errors {len(result.errors)}, skipped {len(result.skipped)}",
                file=out,
            )
            for test, details in result.failures + result.errors:
                print(f"* `{test.id()}` - {details.strip().splitlines()[-1]}", file=out)
    return result.testsRun > len(result.skipped) and result.wasSuccessful()


if __name__ == "__main__":
    raise SystemExit(0 if main() else 1)
