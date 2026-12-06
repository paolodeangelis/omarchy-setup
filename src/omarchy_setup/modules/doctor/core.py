from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, TextIO


class DoctorError(RuntimeError):
    pass


Runner = Callable[[tuple[str, ...], dict[str, str] | None], tuple[int, str]]


def _ping(runner: Runner, command: tuple[str, ...], environment: dict[str, str]) -> tuple[int, str]:
    # Read-only probes may time out while the newly started shell loads plugins.
    for attempt in range(3):
        code, detail = runner(command, environment)
        if code == 0 or detail != "omarchy-shell is not responding" or attempt == 2:
            return code, detail
        time.sleep(0.3)
    raise AssertionError("unreachable")

MENU_ROUTES = ("root", "apps", "capture", "toggle", "hardware", "background", "theme", "system", "setup", "style", "share", "reminder")
SHELL_ERROR_PATTERN = re.compile(
    r"ReferenceError|TypeError|Cannot assign|Unable to assign|is not a type|Failed to load|segfault|crash|fatal",
    re.IGNORECASE,
)
# Omarchy 4.0.4's stock panel Loader assigns `bar` after construction. Opening
# a panel can therefore emit these exact null-style warnings before the first
# assignment; the pristine-shell acceptance run produces the same signatures.
# Keep the exception narrow so lifecycle, assignment, loading, and plugin-host
# errors still fail doctor and VM acceptance.
KNOWN_PANEL_STARTUP_WARNINGS = (
    re.compile(r"\bINFO: Crash handling disabled\.\s*$", re.IGNORECASE),
    re.compile(
        r"/shell/plugins/panels/[^/]+/Panel\.qml.*TypeError: Cannot read property "
        r"'(?:foreground|fontFamily|urgent)' of null",
        re.IGNORECASE,
    ),
    re.compile(
        r"/plugins/aabulkhairov\.battery-insights/Widget\.qml.*TypeError: Cannot read property "
        r"'(?:foreground|fontFamily)' of null",
        re.IGNORECASE,
    ),
    re.compile(
        r"/shell/plugins/services/media/BarWidget\.qml.*TypeError: Cannot read property "
        r"'(?:barForeground|foreground|fontFamily|vertical)' of null",
        re.IGNORECASE,
    ),
    re.compile(
        r"@plugins/bar/Bar\.qml.*TypeError: Cannot read property 'pluginBarApiFor' of undefined "
        r"\(exception occurred during delayed function evaluation\)",
        re.IGNORECASE,
    ),
    re.compile(
        r"@Ui/PopupCard\.qml\[35:3\]: Unable to assign \[undefined\] to double",
        re.IGNORECASE,
    ),
)


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    detail: str


def _default_runner(command: tuple[str, ...], environment: dict[str, str] | None = None) -> tuple[int, str]:
    result = subprocess.run(command, text=True, capture_output=True, check=False, env=environment)
    return result.returncode, (result.stdout or result.stderr).strip()


def _active_shell_path(output: str, expected: str | None = None) -> Path | None:
    matches = re.findall(r"^\s*Config path:\s*(.+?)/shell/shell\.qml\s*$", output, re.MULTILINE)
    if expected and expected in matches:
        return Path(expected)
    return Path(matches[-1]) if matches else None


def active_shell_pid(output: str, shell_root: Path) -> str | None:
    blocks = re.split(r"(?=^Instance )", output, flags=re.MULTILINE)
    expected = f"Config path: {shell_root}/shell/shell.qml"
    for block in blocks:
        if expected in block and (match := re.search(r"^\s*Process ID:\s*(\d+)\s*$", block, re.MULTILINE)):
            return match.group(1)
    return None


def shell_log_findings(log: str) -> tuple[list[str], list[str]]:
    suspicious: list[str] = []
    known_stock: list[str] = []
    for line in log.splitlines():
        line = re.sub(r"\x1b\[[0-9;]*m", "", line)
        if not SHELL_ERROR_PATTERN.search(line):
            continue
        if any(pattern.search(line) for pattern in KNOWN_PANEL_STARTUP_WARNINGS):
            known_stock.append(line)
        else:
            suspicious.append(line)
    return suspicious, known_stock


def collect_checks(*, runner: Runner = _default_runner, home: Path | None = None) -> list[Check]:
    home = home or Path.home()
    checks: list[Check] = []
    expected = os.environ.get("OMARCHY_PATH")
    code, listing = runner(("quickshell", "list", "--all"), None)
    active = _active_shell_path(listing, expected) if code == 0 else None
    checks.append(Check("shell process", active is not None, str(active or listing or "not running")))

    if active is not None:
        shell_root = active
        environment = os.environ.copy()
        environment["OMARCHY_PATH"] = str(shell_root)
        environment["QML2_IMPORT_PATH"] = str(shell_root / "shell")
        code, detail = _ping(runner, ("omarchy-shell", "shell", "ping"), environment)
        checks.append(Check("shell IPC", code == 0, detail or "ok"))
        code, detail = _ping(runner, ("omarchy-shell", "shell", "call", "omarchy.menu", "ping", "{}"), environment)
        checks.append(Check("menu IPC", code == 0 and detail.endswith("ok"), detail or "unavailable"))
        code, detail = _ping(runner, ("omarchy-shell", "osd", "ping"), environment)
        checks.append(Check("OSD IPC", code == 0 and detail.endswith("ok"), detail or "unavailable"))
        if expected and Path(expected) != shell_root:
            # A terminal opened before a theme switch keeps its old export;
            # Hyprland keybinds use the live compositor environment instead.
            # Report this as an actionable note, not a broken-desktop failure.
            checks.append(Check("caller environment", True, f"stale shell export {expected}; compositor uses {shell_root}"))
        else:
            checks.append(Check("caller environment", True, str(shell_root)))
    else:
        checks.extend([Check("shell IPC", False, "skipped"), Check("menu IPC", False, "skipped"), Check("OSD IPC", False, "skipped")])

    binding_files = [
        home / ".config/omarchy/default/hypr/bindings/utilities.lua",
        Path("/usr/share/omarchy/default/hypr/bindings/utilities.lua"),
    ]
    utility = next((path for path in binding_files if path.is_file()), None)
    utility_text = utility.read_text(errors="replace") if utility else ""
    menu_route = "omarchy-menu toggle system" in utility_text or 'menu = "system"' in utility_text
    checks.append(Check("system menu binding", "SUPER + ESCAPE" in utility_text and menu_route, str(utility or "missing")))

    media_files = [home / ".config/omarchy/default/hypr/bindings/media.lua", Path("/usr/share/omarchy/default/hypr/bindings/media.lua")]
    media = next((path for path in media_files if path.is_file()), None)
    media_text = media.read_text(errors="replace") if media else ""
    volume_route = "omarchy-audio-output-volume raise" in media_text or "omarchy-audio-output-volume +" in media_text
    checks.append(Check("media bindings", volume_route and "omarchy-brightness-display" in media_text, str(media or "missing")))

    for command in ("omarchy-menu", "omarchy-osd", "omarchy-audio-output-volume"):
        checks.append(Check(command, shutil.which(command) is not None, shutil.which(command) or "not found"))

    pid = active_shell_pid(listing, active) if active else None
    if pid:
        code, log = runner(("journalctl", "--user", "-t", "omarchy-shell", "--no-pager", f"_PID={pid}"), None)
    else:
        code, log = 1, ""
    errors, known_stock = shell_log_findings(log) if code == 0 else ([], [])
    detail = f"{len(errors)} suspicious line(s)"
    if known_stock:
        detail += f"; {len(known_stock)} known panel startup warning(s)"
    checks.append(Check("recent shell log", code == 0 and not errors, detail if code == 0 else "unavailable"))
    return checks


def run_doctor(*, quiet: bool = False, ui: bool = False, stdout: TextIO | None = None, runner: Runner = _default_runner) -> int:
    stdout = stdout or __import__("sys").stdout
    checks = collect_checks(runner=runner)
    if ui:
        active_listing = runner(("quickshell", "list", "--all"), None)[1]
        active = _active_shell_path(active_listing, os.environ.get("OMARCHY_PATH"))
        if active:
            environment = os.environ.copy()
            environment["OMARCHY_PATH"] = str(active)
            environment["QML2_IMPORT_PATH"] = str(active / "shell")
            route_failures = []
            for route in MENU_ROUTES:
                code, detail = runner(("omarchy-menu", "summon", route), environment)
                runner(("omarchy-menu", "close"), environment)
                if code != 0:
                    route_failures.append(f"{route} ({detail or 'no response'})")
            checks.append(Check("menu route smoke", not route_failures, ", ".join(route_failures) or f"{len(MENU_ROUTES)} routes"))
            code, detail = runner(("omarchy-osd", "-i", "volume-high", "-p", "50", "-d", "400"), environment)
            checks.append(Check("OSD smoke", code == 0, detail or "ok"))
        else:
            checks.append(Check("menu route smoke", False, "shell not running"))
            checks.append(Check("OSD smoke", False, "shell not running"))
    failed = [check for check in checks if not check.ok]
    if not quiet:
        for check in checks:
            marker = "OK" if check.ok else "FAIL"
            print(f"[{marker}] {check.name}: {check.detail}", file=stdout)
    return 1 if failed else 0
