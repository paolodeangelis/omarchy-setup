"""Render evidence-backed Actions results without copying aggregate statuses."""
import collections
import json
import os
from pathlib import Path
import sys


def cell(value):
    return str(value).replace("|", "\\|").replace("\n", " ").replace("\r", " ").replace("<", "&lt;").replace(">", "&gt;")


def acceptance_failed(root):
    for path in root.rglob("results-*.jsonl"):
        for line in path.read_text().splitlines():
            try:
                if line.strip() and json.loads(line).get("status") != "PASS":
                    return True
            except (ValueError, AttributeError):
                return True
    return False


def job_failed(environment):
    return any(environment.get(key) in {"failure", "cancelled"} for key in (
        "CHECKS", "RELEASE", "VERSION_BASELINE", "FRESH_CANDIDATE",
        "UPGRADE_CANDIDATE", "WINAPPS",
    ))


def render(root, environment):
    lines = ["# Omarchy compatibility results", "",
             f"Baseline: **{cell(environment.get('BASELINE', 'unresolved'))}** · "
             f"Candidate: **{cell(environment.get('CANDIDATE', 'unresolved'))}** · "
             f"Fresh ISO: **{cell(environment.get('CANDIDATE_ISO_STATUS', 'unresolved'))}**", "",
             "Job results below are aggregates. Individual recorded checks follow separately.", "",
             "| Job | Result |", "|---|---|"]
    for title, key in (("Fast checks", "CHECKS"), ("Release resolution", "RELEASE"),
                       ("Pre-commit and Action syntax", "PRE_COMMIT"),
                       ("Python compilation", "COMPILE"),
                       ("Unit and integration tests", "UNIT_INTEGRATION"),
                       ("Bootstrap CLI parsing", "BOOTSTRAP_CLI"),
                       ("Installer CLI parsing", "INSTALLER_CLI"),
                       ("Fresh baseline", "VERSION_BASELINE"), ("Fresh candidate", "FRESH_CANDIDATE"),
                       ("Configured upgrade", "UPGRADE_CANDIDATE"),
                       ("Windows RemoteApps on Ubuntu/Xvfb", "WINAPPS")):
        lines.append(f"| {title} | {cell(environment.get(key) or 'UNKNOWN').upper()} |")
    records = []
    problems = []
    for path in sorted(root.rglob("results-*.jsonl")):
        for number, line in enumerate(path.read_text().splitlines(), 1):
            try:
                row = json.loads(line)
                for key in ("target", "phase", "name", "status", "seconds", "exit_code"):
                    row[key]
                row.setdefault("category", "core")
                records.append(row)
            except (ValueError, KeyError, TypeError):
                problems.append(f"Unreadable result: {path.name}:{number}")
    counts = collections.Counter(row["status"] for row in records)
    lines += ["", "## Recorded acceptance checks", "",
              f"Passed: **{counts['PASS']}** · Failed: **{counts['FAIL']}** · "
              f"Total recorded: **{len(records)}**", "",
              "Unreached checks are not counted as passes or failures. Missing evidence remains UNKNOWN."]
    failures = [row for row in records if row["status"] != "PASS"]
    if failures:
        lines += ["", "### Failures", ""]
        for category, title in (("core", "Core utility/system"), ("plugin", "Moving third-party plugin")):
            selected = [row for row in failures if row["category"] == category]
            if selected:
                lines.append(f"- **{title} failures: {len(selected)}**")
                for row in selected:
                    lines.append(f"  - {cell(row['target'])}/{cell(row['phase'])}: {cell(row['name'])} "
                                 f"— exit {cell(row['exit_code'])}, {cell(row['seconds'])}s.")
    if not records:
        lines += ["", "**No acceptance records available. Inspect job logs; no guest checks can be certified.**"]
    lines += ["", "<details><summary>All recorded acceptance checks</summary>", "",
              "| Target | Phase | Category | Check | Result | Seconds | Exit |", "|---|---|---|---|---|---:|---:|"]
    for row in records:
        lines.append("| " + " | ".join(cell(row[k]) for k in
                     ("target", "phase", "category", "name", "status", "seconds", "exit_code")) + " |")
    lines += ["", "</details>", "", "## Warnings and coverage gaps", ""]
    checksum_rows = set()
    for path in sorted(root.rglob('source-checksums.jsonl')):
        for line in path.read_text().splitlines():
            row = json.loads(line)
            checksum_rows.add(tuple(row[key] for key in ('package', 'source', 'algorithm', 'expected', 'actual')))
    if checksum_rows:
        lines += ["", "### Unverified package sources accepted in disposable CI", "",
                  "**Source integrity exceptions occurred. A passing compatibility result does not certify these downloads. Local installations retain checksum enforcement.**", "",
                  "| Package | Source | Algorithm | Expected | Downloaded |", "|---|---|---|---|---|"]
        for row in sorted(checksum_rows):
            lines.append('| ' + ' | '.join(cell(value) for value in row) + ' |')
    for problem in problems:
        lines.append(f"- {cell(problem)}")
    warnings = collections.Counter()
    runtime_errors = collections.Counter()
    for path in sorted(root.rglob("guest.log")):
        for line in path.read_text(errors="replace").splitlines():
            if "[WARN]" in line or "warning:" in line.lower() or "suspicious line(s)" in line:
                warnings[line.strip()] += 1
            if "RuntimeError:" in line:
                runtime_errors[line.strip()] += 1
    if runtime_errors:
        lines += ["", "### Exact terminal failures", ""]
        for message, count in runtime_errors.most_common(20):
            lines.append(f"- {count}× {cell(message)}")
    if warnings:
        lines += ["", "<details><summary>Guest warnings and shell-log assessments (occurrence counts)</summary>", ""]
        for message, count in warnings.most_common(40):
            lines.append(f"- {count}× {cell(message)}")
        if len(warnings) > 40:
            lines.append(f"- {len(warnings) - 40} additional distinct messages remain in guest.log.")
        lines += ["", "</details>", ""]
    lines += [
        "- WinApps inside Omarchy: preparation is dry-run only; upgraded Hyprland/RemoteApp integration is UNVERIFIED.",
        "- Windows job: direct FreeRDP/Notepad/Edge on Ubuntu/Xvfb; it does not exercise the installed WinApps launcher.",
        "- Radar preview clicks, Spaces interaction, animation smoothness, physical monitors and account login: UNVERIFIED.",
        "- Desktop groups contain IPC/layer checks, screenshots and selected OCR assertions; screenshots alone are not visual approval.",
        "- Updater uses a CI terminal adapter: preserved log and sudo TTY, bounded status refresh, harness-owned reboot.",
        "- Inspect artifacts for full logs, screenshots, actual versions and package inventories.",
    ]
    server = environment.get("GITHUB_SERVER_URL", "https://github.com")
    repo = environment.get("GITHUB_REPOSITORY", "")
    run = environment.get("GITHUB_RUN_ID", "")
    if repo and run:
        lines += ["", f"[Job logs and downloadable diagnostics]({server}/{repo}/actions/runs/{run})"]
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    root = Path(sys.argv[1])
    output = render(root, os.environ)
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as stream:
        stream.write(output)
    if acceptance_failed(root) or job_failed(os.environ):
        raise SystemExit(1)
