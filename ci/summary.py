"""Render GitHub Actions results without executing anything from test artifacts."""

import json
import os
from datetime import datetime
from html import escape
from pathlib import Path
from xml.etree import ElementTree


def elapsed(job):
    if not job.get("completed_at"):
        return "n/a"
    start, end = (datetime.fromisoformat(job[key]) for key in ("started_at", "completed_at"))
    minutes, seconds = divmod(int((end - start).total_seconds()), 60)
    return f"{minutes}m {seconds:02}s"


def read_suite(folder):
    data = json.loads((folder / "results.json").read_text())
    coverage = folder / "coverage.xml"
    percent = "n/a"
    if coverage.exists():
        rate = ElementTree.parse(coverage).getroot().attrib["line-rate"]
        percent = f"{float(rate):.1%}"
    return data["passed"], data["failed"], data["skipped"], percent, data["failures"]


SUITES = {"Tests (Python 3.14)": "tests-3.14", "Tests (Python 3.15)": "tests-3.15"}


def render(root, jobs, artifacts):
    print("| Suite | Status | Passed | Failed | Skipped | Lines covered | Time | Report |")
    print("|---|---|---:|---:|---:|---:|---:|---|")
    issues = []
    total = 0
    reports_read = 0
    available = set(SUITES.values()) & artifacts.keys()
    for job_name, artifact in SUITES.items():
        job = jobs.get(job_name, {})
        label = f"[{job_name}]({job['html_url']})" if job else job_name
        status = job.get("conclusion") or "unavailable"
        link = f"[Download]({artifacts[artifact]})" if artifact in artifacts else "n/a"
        folder = root / artifact
        if not folder.is_dir() and available == {artifact}:
            folder = root
        try:
            passed, failed, skipped, coverage, names = read_suite(folder)
            total += passed + failed + skipped
            reports_read += 1
            if failed and not names:
                issues.append(f"{job_name}: {failed} tests failed")
            if not passed and not failed:
                issues.append(f"{job_name}: no tests executed")
            for name in names:
                issues.append(f"{job_name}: {name}")
        except (OSError, KeyError, ValueError, IndexError, ElementTree.ParseError):
            passed = failed = skipped = coverage = "n/a"
            issues.append(f"{job_name}: report unavailable, check the job log")
        for step in job.get("steps", []):
            if step["conclusion"] == "failure":
                issues.append(f"{job_name}: {step['name']} failed")
        if status == "failure" and not any(
            step["conclusion"] == "failure" for step in job.get("steps", [])
        ):
            issues.append(f"{job_name}: job failed")
        status = "✅ Passed" if status == "success" else status.capitalize()
        print(
            f"| {label} | {status} | {passed} | {failed} | {skipped} | {coverage} | {elapsed(job)} | {link} |"
        )
    if reports_read:
        label = "Total tests" if reports_read == len(SUITES) else "Tests in available reports"
        print(f"\n**{label}** {total}")
    if issues:
        print("\n### Needs attention")
        for issue in issues[:30]:
            print(f"- <code>{escape(issue[:300])}</code>")
        if len(issues) > 30:
            print(f"See logs for {len(issues) - 30} more issues.")


if __name__ == "__main__":
    root = Path(os.environ["RUNNER_TEMP"])
    jobs = json.loads((root / "jobs.json").read_text())["jobs"]
    artifacts = json.loads((root / "artifacts.json").read_text())["artifacts"]
    url = f"{os.environ['GITHUB_SERVER_URL']}/{os.environ['GITHUB_REPOSITORY']}/actions/runs/{os.environ['GITHUB_RUN_ID']}"
    render(
        root / "reports",
        {job["name"]: job for job in jobs},
        {a["name"]: f"{url}/artifacts/{a['id']}" for a in artifacts},
    )
