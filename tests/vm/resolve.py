"""Resolve official releases; never silently substitute a different ISO."""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


def version(value):
    if not re.fullmatch(r"v?\d+\.\d+\.\d+", value):
        raise ValueError(f"not a stable Omarchy release: {value!r}")
    return tuple(map(int, value.removeprefix("v").split(".")))


STABLE_DB_URL = "https://pkgs.omarchy.org/stable/x86_64/omarchy.db"


def fetch(url, attempts=3, *, binary=False):
    headers = {"User-Agent": "omarchy-setup-ci"}
    if url.startswith("https://api.github.com/") and os.environ.get("GH_TOKEN"):
        headers["Authorization"] = "Bearer " + os.environ["GH_TOKEN"]
    for attempt in range(attempts):
        try:
            with urlopen(Request(url, headers=headers), timeout=60) as response:
                content = response.read()
                return content if binary else content.decode()
        except HTTPError as error:
            if error.code != 429 and error.code < 500:
                raise
            if attempt == attempts - 1:
                raise
        except (TimeoutError, URLError, ConnectionError):
            if attempt == attempts - 1:
                raise
        time.sleep(2 ** attempt)
    raise AssertionError("unreachable")


def stable_release():
    """Resolve what `omarchy update` can install from the official stable repo."""
    with tempfile.NamedTemporaryFile() as database:
        database.write(fetch(STABLE_DB_URL, binary=True))
        database.flush()
        members = subprocess.check_output(("tar", "-tf", database.name), text=True).splitlines()
        matches = [member for member in members if re.fullmatch(r"omarchy-[0-9][^/]*/desc", member)]
        if len(matches) != 1:
            raise ValueError("official stable database does not contain exactly one omarchy package")
        description = subprocess.check_output(("tar", "-xOf", database.name, matches[0]), text=True)
    match = re.search(r"^%VERSION%\n(\d+\.\d+\.\d+)-", description, re.MULTILINE)
    if not match:
        raise ValueError("official stable database has no stable omarchy version")
    return match.group(1)


def plan(config, mode, latest, baseline=""):
    if mode not in {"pinned", "upgrade", "latest"}:
        raise ValueError(f"unknown VM mode: {mode}")
    pinned = baseline or config["baseline"]
    version(pinned)
    if pinned != config["baseline"] and pinned not in config.get("upgrade_drills", {}):
        raise ValueError(f"unreviewed upgrade-drill baseline: {pinned}")
    candidate = pinned if mode == "pinned" else latest.removeprefix("v")
    version(candidate)
    newer = version(candidate) > version(pinned)
    return {
        "mode": mode, "baseline": pinned, "candidate": candidate,
        "run": mode == "pinned" or newer,
        "upgrade_run": newer,
        "install_version": candidate if mode == "latest" else pinned,
        "harness_commit": config["harness_commit"],
    }


def iso_name(release):
    suffix = "-x86" if version(release) >= (4, 5, 0) else ""
    return f"omarchy-{release}{suffix}.iso"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("pinned", "upgrade", "latest"))
    parser.add_argument("--candidate", default="")
    parser.add_argument("--baseline", default="")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    config = json.loads(Path(__file__).with_name("releases.json").read_text())
    latest = stable_release() if args.mode != "pinned" else config["baseline"]
    if args.candidate and version(args.candidate) != version(latest):
        raise ValueError("requested candidate is no longer the latest release; rerun discovery")
    result = plan(config, args.mode, latest, args.baseline)
    if result["run"]:
        name = iso_name(result["install_version"])
        url = f"https://iso.omarchy.org/{name}"
        try:
            parts = fetch(url + ".sha256").split()
        except HTTPError as error:
            if args.mode == "latest" and error.code == 404:
                result.update(run=False, candidate_iso_status="unavailable")
                checksum = None
            else:
                raise
        else:
            if not parts:
                raise ValueError("empty official ISO checksum")
            checksum = parts[0].lower()
        if checksum is not None and not re.fullmatch(r"[a-fA-F0-9]{64}", checksum):
            raise ValueError("invalid official ISO checksum")
        expected_checksum = None
        if result["install_version"] == config["baseline"]:
            expected_checksum = config["baseline_iso_sha256"]
        elif result["install_version"] in config.get("upgrade_drills", {}):
            expected_checksum = config["upgrade_drills"][result["install_version"]]["iso_sha256"]
        if expected_checksum and checksum != expected_checksum:
            raise ValueError("official baseline checksum differs from reviewed checksum")
        if checksum is not None:
            tag = "v" + result["install_version"]
            ref = json.loads(fetch(f"https://api.github.com/repos/omacom/omarchy/commits/{tag}"))
            result.update(iso_url=url, iso_name=name, iso_sha256=checksum,
                          upstream_commit=ref["sha"], candidate_iso_status="available")
            if args.mode == "upgrade":
                target = json.loads(fetch(f'https://api.github.com/repos/omacom/omarchy/commits/v{result["candidate"]}'))
                result["candidate_commit"] = target["sha"]
    args.output.write_text(json.dumps(result, indent=2) + "\n")
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as output:
            for key, value in result.items():
                print(f"{key}={str(value).lower() if isinstance(value, bool) else value}", file=output)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
