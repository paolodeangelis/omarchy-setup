"""Pure CI planning/adapter tests; never boot or mutate the host."""
import importlib.util
import io
from pathlib import Path
import tarfile
import unittest
from unittest.mock import MagicMock, call, patch
import json
import os
import subprocess
import sys
import tempfile
from contextlib import redirect_stdout
from io import StringIO


def module(name):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).parent / "vm" / f"{name}.py")
    loaded = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loaded)
    return loaded


class VmCiTests(unittest.TestCase):
    def setUp(self):
        self.resolve = module("resolve")
        self.host = module("host")
        self.config = {
            "baseline": "4.0.5",
            "harness_commit": "reviewed",
            "upgrade_drills": {"4.0.3": {"iso_sha256": "reviewed"}},
        }

    def test_pinned_does_not_follow_latest(self):
        plan = self.resolve.plan(self.config, "pinned", "v9.0.0")
        self.assertEqual(plan["install_version"], "4.0.5")
        self.assertTrue(plan["run"])

    def test_candidate_skips_equal_and_older(self):
        for mode in ("latest", "upgrade"):
            for version in ("v4.0.4", "v4.0.3"):
                self.assertFalse(self.resolve.plan(self.config, mode, version)["run"])

    def test_upgrade_installs_baseline_latest_installs_candidate(self):
        for mode, expected in (("upgrade", "4.0.5"), ("latest", "4.0.10")):
            plan = self.resolve.plan(self.config, mode, "v4.0.10")
            self.assertTrue(plan["run"])
            self.assertEqual(plan["install_version"], expected)

    def test_iso_name_uses_architecture_suffix_from_4_5(self):
        self.assertEqual(self.resolve.iso_name("4.0.6"), "omarchy-4.0.6.iso")
        self.assertEqual(self.resolve.iso_name("4.5.0"), "omarchy-4.5.0-x86.iso")
        self.assertEqual(self.resolve.iso_name("4.6.0"), "omarchy-4.6.0-x86.iso")

    def test_reviewed_upgrade_drill_uses_older_baseline(self):
        upgrade = self.resolve.plan(self.config, "upgrade", "v4.0.4", "4.0.3")
        fresh = self.resolve.plan(self.config, "latest", "v4.0.4", "4.0.3")
        self.assertEqual(upgrade["install_version"], "4.0.3")
        self.assertEqual(fresh["install_version"], "4.0.4")
        self.assertTrue(upgrade["run"])
        self.assertTrue(fresh["run"])

    def test_upgrade_drill_rejects_unreviewed_baseline(self):
        with self.assertRaisesRegex(ValueError, "unreviewed"):
            self.resolve.plan(self.config, "upgrade", "v4.0.4", "4.0.2")

    def test_reject_unstable_and_shell_input(self):
        for value in ("4.0.4-1", "4.1.0-rc1", "latest", "4.0.4;true", ""):
            with self.assertRaises(ValueError):
                self.resolve.version(value)

    def test_adapter_requires_exactly_one_reviewed_anchor(self):
        for text in ("", "anchor anchor"):
            with self.assertRaises(RuntimeError):
                self.host.replace_once(text, "anchor", "replacement")
        self.assertEqual(self.host.replace_once("anchor", "anchor", "new"), "new")

    def test_harness_output_is_live_and_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            log_path = Path(directory) / "harness.log"
            live = StringIO()
            with log_path.open("w") as log, redirect_stdout(live):
                self.host.run_streamed(
                    (sys.executable, "-c", "print('vm progress', flush=True)"), log
                )
            self.assertEqual(live.getvalue(), "vm progress\n")
            self.assertEqual(log_path.read_text(), "vm progress\n")

    def test_notification_archive_ocr_allows_minor_last_word_misread(self):
        desktop = module("desktop")
        self.assertTrue(desktop.text_visible(
            "Notification archive integration prove", "Notification archive integration"
        ))
        self.assertFalse(desktop.text_visible(
            "Notification archive content not visible", "Notification archive integration"
        ))

    def test_reject_unknown_mode(self):
        with self.assertRaises(ValueError):
            self.resolve.plan(self.config, "typo", "v4.0.5")

    def test_release_fetch_retries_transient_timeout(self):
        response = MagicMock()
        response.__enter__.return_value.read.return_value = b'content'
        with patch.object(
            self.resolve, "urlopen", side_effect=(TimeoutError("slow"), response)
        ) as request, patch.object(self.resolve.time, "sleep") as pause:
            self.assertEqual(self.resolve.fetch("https://example.test"), "content")
        self.assertEqual(request.call_count, 2)
        pause.assert_called_once_with(1)

    def test_stable_release_comes_from_official_package_database(self):
        archive = io.BytesIO()
        description = b"%NAME%\nomarchy\n\n%VERSION%\n4.6.0-1\n"
        with tarfile.open(fileobj=archive, mode="w") as database:
            entry = tarfile.TarInfo("omarchy-4.6.0-1/desc")
            entry.size = len(description)
            database.addfile(entry, io.BytesIO(description))
        with patch.object(self.resolve, "fetch", return_value=archive.getvalue()):
            self.assertEqual(self.resolve.stable_release(), "4.6.0")

    def test_shell_readiness_retries_only_transient_startup_error(self):
        helper = Path(__file__).parent / "vm" / "shell-readiness.sh"
        with tempfile.TemporaryDirectory() as directory:
            command = Path(directory) / "omarchy-shell"
            state = Path(directory) / "calls"
            command.write_text(
                "#!/bin/bash\n"
                f"state={str(state)!r}\n"
                "count=0; [[ ! -f $state ]] || read -r count < $state\n"
                "count=$((count + 1)); printf '%s\\n' \"$count\" > $state\n"
                "if ((count == 1)); then echo 'omarchy-shell is not running' >&2; exit 1; fi\n"
                "if ((count == 2)); then echo 'omarchy-shell is not responding' >&2; exit 1; fi\n"
                "exit 0\n"
            )
            command.chmod(0o755)
            env = {**os.environ, "PATH": f"{directory}:{os.environ['PATH']}"}
            completed = subprocess.run(
                ["bash", "-c", f"source {helper}; wait_for_shell 3 0"],
                env=env, text=True, capture_output=True, check=False,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertEqual(state.read_text().strip(), "3")

            command.write_text("#!/bin/bash\necho 'permission denied' >&2\nexit 1\n")
            command.chmod(0o755)
            state.unlink()
            completed = subprocess.run(
                ["bash", "-c", f"source {helper}; wait_for_shell 3 0"],
                env=env, text=True, capture_output=True, check=False,
            )
            self.assertNotEqual(completed.returncode, 0)
            self.assertIn("permission denied", completed.stderr)
            self.assertFalse(state.exists())

    def test_shell_discovery_retries_until_active_path_is_listed(self):
        helper = Path(__file__).parent / "vm" / "shell-readiness.sh"
        with tempfile.TemporaryDirectory() as directory:
            command = Path(directory) / "quickshell"
            state = Path(directory) / "calls"
            command.write_text(
                "#!/bin/bash\n"
                f"state={str(state)!r}\n"
                "count=0; [[ ! -f $state ]] || read -r count < $state\n"
                "count=$((count + 1)); printf '%s\\n' \"$count\" > $state\n"
                "if ((count == 1)); then echo 'omarchy-shell is not running' >&2; exit 1; fi\n"
                "if ((count == 2)); then exit 0; fi\n"
                "echo '  Config path: /usr/share/omarchy/shell/shell.qml'\n"
            )
            command.chmod(0o755)
            env = {**os.environ, "PATH": f"{directory}:{os.environ['PATH']}"}
            completed = subprocess.run(
                ["bash", "-c", f"source {helper}; wait_for_shell_path 3 0"],
                env=env, text=True, capture_output=True, check=False,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertEqual(completed.stdout.strip(), "/usr/share/omarchy")
            self.assertEqual(state.read_text().strip(), "3")

    def test_stock_menu_summon_retries_only_startup_failures(self):
        helper = Path(__file__).parent / "vm" / "shell-readiness.sh"
        with tempfile.TemporaryDirectory() as directory:
            command = Path(directory) / "omarchy-shell"
            state = Path(directory) / "calls"
            command.write_text(
                "#!/bin/bash\n"
                f"state={str(state)!r}\n"
                "count=0; [[ ! -f $state ]] || read -r count < $state\n"
                "count=$((count + 1)); printf '%s\\n' \"$count\" > $state\n"
                "if ((count == 1)); then echo 'omarchy-shell is not responding' >&2; exit 1; fi\n"
                "if ((count == 2)); then echo 'Call failed: The name is not activatable' >&2; exit 1; fi\n"
                "exit 0\n"
            )
            command.chmod(0o755)
            env = {**os.environ, "PATH": f"{directory}:{os.environ['PATH']}"}
            completed = subprocess.run(
                ["bash", "-c", f"source {helper}; summon_menu_when_ready 3 0"],
                env=env, text=True, capture_output=True, check=False,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertEqual(state.read_text().strip(), "3")

    def test_cli_skip_does_not_fetch_iso(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "release.json"
            with patch.object(sys, "argv", ["resolve", "latest", "--output", str(output)]), \
                    patch.object(self.resolve, "stable_release", return_value="4.0.3") as release, \
                    patch.object(self.resolve, "fetch") as fetch, \
                    patch.dict(os.environ, {"GITHUB_OUTPUT": str(Path(directory) / "outputs")}):
                self.resolve.main()
            self.assertFalse(json.loads(output.read_text())["run"])
            release.assert_called_once_with()
            fetch.assert_not_called()

    def test_cli_missing_candidate_iso_preserves_upgrade_check(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "release.json"
            missing = self.resolve.HTTPError(
                "https://iso.omarchy.org/omarchy-4.6.0-x86.iso.sha256", 404,
                "Not Found", {}, None,
            )
            with patch.object(sys, "argv", ["resolve", "latest", "--output", str(output)]), \
                    patch.object(self.resolve, "stable_release", return_value="4.6.0"), \
                    patch.object(self.resolve, "fetch", side_effect=(missing,)), \
                    patch.dict(os.environ, {"GITHUB_OUTPUT": str(Path(directory) / "outputs")}):
                self.resolve.main()
            result = json.loads(output.read_text())
            self.assertFalse(result["run"])
            self.assertTrue(result["upgrade_run"])
            self.assertEqual(result["candidate_iso_status"], "unavailable")
            missing.close()

    def test_cli_bad_checksum_never_writes_success(self):
        for checksum in ("", "bad", "0" * 64):
            with self.subTest(checksum=checksum), tempfile.TemporaryDirectory() as directory:
                output = Path(directory) / "release.json"
                with patch.object(sys, "argv", ["resolve", "pinned", "--output", str(output)]), \
                        patch.object(self.resolve, "fetch", return_value=checksum), \
                        self.assertRaises(ValueError):
                    self.resolve.main()
                self.assertFalse(output.exists())

    def test_harness_adapter_keeps_disk_and_tar_without_tty(self):
        fixture = '''omarchy-pkg-add qemu-full edk2-ovmf socat imagemagick tesseract tesseract-data-eng
wait_for_ssh() {
  local timeout="$1" failure_name="${2:-failure-session-ssh-timeout}" waited=0
  while ! ssh_guest true 2>/dev/null; do
    if ((waited >= timeout)); then
      capture_console "$failure_name"
      echo "Timed out after ${timeout}s waiting for SSH" >&2
      return 1
    fi
    sleep 5
    ((waited += 5))
  done
}
bootstrap_ssh() {
  local attempt
  for attempt in 1 2 3; do
    press ctrl-alt-f3
    sleep 8
    press ret # settle a half-typed prompt from a previous attempt
    sleep 2
    type_text "$GUEST_USER"
    capture_console "success-first-boot-03-console-username"
    press ret
    sleep 3
    type_text "$GUEST_PASSWORD"
    press ret
    sleep 4
    type_text "curl -fsS http://10.0.2.2:$HTTP_PORT/bootstrap -o /tmp/bs && bash /tmp/bs"
    capture_console "success-first-boot-05-bootstrap-command"
    press ret

    if wait_for_ssh 120 "failure-first-boot-ssh-timeout-$attempt"; then
      return 0
    fi
  done
}
ssh_guest "OMARCHY_PATH=/usr/share/omarchy OMARCHY_ACCEPTANCE_DIR=/tmp/omarchy-acceptance"
  wait_for_screen_any "Conf *irm>" "you just typed" 60
  type_text "$GUEST_PASSWORD"
  capture_console "success-installer-05-password-confirmation"
  press ret

  wait_for_screen "look right" 60
guest_layer_present() {
  local namespace="$1"

  ssh_session "hyprctl -j layers | jq -e --arg namespace '$namespace' \\
    '[.. | objects | select(.namespace? == \\$namespace)] | length > 0'"
}
  if ! wait_for_guest_state "$name shortcut opens" 15 guest_layer_present "$namespace"; then
    return 1
  fi
  capture_console "success-shortcut-$name"

  press esc
  log "Collecting artifacts into $RUN_DIR"
ssh_guest "tar -cf - /tmp/omarchy-acceptance"
'''
        for upgrade in (False, True):
            adapted = self.host.adapt_harness(fixture, upgrade)
            subprocess.run(["bash", "-n"], input=adapted, text=True, check=True)
            self.assertNotIn("omarchy-pkg-add", adapted)
            self.assertIn('ssh_guest -tt "OMARCHY_ACCEPTANCE_TEST_TIMEOUT=', adapted)
            self.assertIn('ssh_guest "tar ', adapted)
            self.assertEqual('start_vm "$RUN_DIR/run.qcow2"' in adapted, upgrade)
            self.assertIn('log "SSH bootstrap attempt $attempt/3"', adapted)
            self.assertIn('wait_for_screen "login:" 30', adapted)
            self.assertIn('wait_for_screen "Password:" 20', adapted)
            self.assertIn('if wait_for_ssh "$ssh_timeout"', adapted)
            self.assertIn('... waiting for SSH (${waited}/${timeout}s)', adapted)
            self.assertIn('wait_for_screen_any "digits, and dashes" "look right" 60', adapted)
            self.assertIn('shortcut opens" 30 guest_layer_present', adapted)
            for binding, expected in (("omarchy.dock apps", 0), ('{ ipc = "omarchy.dock.apps" }', 0), ('{ menu = "apps" }', 1)):
                result = subprocess.run(["grep", "-Eq", "omarchy[.]dock[ .]apps"], input=binding, text=True)
                self.assertEqual(result.returncode, expected)
            self.assertIn('capture_console "success-shortcut-$name"\n\n  sleep 1\n  press esc', adapted)
            self.assertIn('tesseract "$RUN_DIR/.apps-grid.ppm" - --psm 4', adapted)
            probe = adapted.split('guest_layer_present() {', 1)[1].split("\n}", 1)[0]
            for present in (False, True):
                script = ('ssh_session() { return ' + ('0' if present else '1') + '; }\n'
                          + 'guest_layer_present() {' + probe + '\n}\n'
                          + 'guest_layer_present omarchy-menu')
                result = subprocess.run(["bash", "-c", script], check=False)
                self.assertEqual(result.returncode, 0 if present else 1)

    def test_harness_browser_smoke_uses_configured_browser(self):
        source = '''ssh_session "setsid -f google-chrome-stable --new-window about:blank >/dev/null 2>&1"
"universal clipboard test opens Chrome" 45
test(\\"(?i)google-chrome\\")
test("(?i)google-chrome")
'''
        adapted = self.host.adapt_browser_smoke(source)
        self.assertIn("omarchy-launch-browser about:blank", adapted)
        self.assertIn("opens default browser", adapted)
        self.assertEqual(adapted.count("(?i)chrom"), 2)
        self.assertNotIn("google-chrome", adapted)

    def test_harness_adapter_supports_ubuntu_firmware_and_imagemagick(self):
        fixture = '''omarchy-pkg-add qemu-full edk2-ovmf socat imagemagick tesseract tesseract-data-eng
OVMF_CODE="/usr/share/edk2/x64/OVMF_CODE.4m.fd"
OVMF_VARS_TEMPLATE="/usr/share/edk2/x64/OVMF_VARS.4m.fd"
  magick "$shot" out.png
  magick "$shot" gray.png
wait_for_ssh() {
  local timeout="$1" failure_name="${2:-failure-session-ssh-timeout}" waited=0
  while ! ssh_guest true 2>/dev/null; do
    if ((waited >= timeout)); then
      capture_console "$failure_name"
      echo "Timed out after ${timeout}s waiting for SSH" >&2
      return 1
    fi
    sleep 5
    ((waited += 5))
  done
}
bootstrap_ssh() {
  local attempt
  for attempt in 1 2 3; do
    press ctrl-alt-f3
    sleep 8
    press ret # settle a half-typed prompt from a previous attempt
    sleep 2
    type_text "$GUEST_USER"
    capture_console "success-first-boot-03-console-username"
    press ret
    sleep 3
    type_text "$GUEST_PASSWORD"
    press ret
    sleep 4
    type_text "curl -fsS http://10.0.2.2:$HTTP_PORT/bootstrap -o /tmp/bs && bash /tmp/bs"
    capture_console "success-first-boot-05-bootstrap-command"
    press ret

    if wait_for_ssh 120 "failure-first-boot-ssh-timeout-$attempt"; then
      return 0
    fi
  done
}
ssh_guest "OMARCHY_PATH=/usr/share/omarchy OMARCHY_ACCEPTANCE_DIR=/tmp/omarchy-acceptance"
  wait_for_screen_any "Conf *irm>" "you just typed" 60
  type_text "$GUEST_PASSWORD"
  capture_console "success-installer-05-password-confirmation"
  press ret

  wait_for_screen "look right" 60
guest_layer_present() {
  local namespace="$1"

  ssh_session "hyprctl -j layers | jq -e --arg namespace '$namespace' \\
    '[.. | objects | select(.namespace? == \\$namespace)] | length > 0'"
}
  if ! wait_for_guest_state "$name shortcut opens" 15 guest_layer_present "$namespace"; then
    return 1
  fi
  capture_console "success-shortcut-$name"

  press esc
  log "Collecting artifacts into $RUN_DIR"
'''
        adapted = self.host.adapt_harness(
            fixture, False, "/usr/share/OVMF/OVMF_CODE_4M.fd",
            "/usr/share/OVMF/OVMF_VARS_4M.fd", "convert",
        )
        self.assertIn('OVMF_CODE="/usr/share/OVMF/OVMF_CODE_4M.fd"', adapted)
        self.assertIn('OVMF_VARS_TEMPLATE="/usr/share/OVMF/OVMF_VARS_4M.fd"', adapted)
        self.assertEqual(adapted.count("  convert "), 2)

    def test_host_refuses_workstation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fake_script = root / "tests/vm/host.py"
            plan = root / "release.json"
            plan.write_text('{}')
            with patch.object(self.host, "__file__", str(fake_script)), \
                    patch.object(sys, "argv", ["host", str(plan)]), \
                    patch.dict(os.environ, {"GITHUB_ACTIONS": "false"}), \
                    patch.object(self.host, "run") as run, \
                    self.assertRaisesRegex(RuntimeError, "never run on the workstation"):
                self.host.main()
            run.assert_not_called()

    def test_desktop_log_requires_evidence_and_rejects_qml_errors(self):
        desktop = module("desktop")
        for log in ("", "-- No entries --\n", "Cannot assign to non-existent property barMargins", "TypeError: undefined"):
            with self.subTest(log=log), self.assertRaises(RuntimeError):
                desktop.validate_log(log)
        desktop.validate_log("Shell configuration loaded")
        desktop.validate_log(
            "file:///usr/share/omarchy/shell/plugins/panels/network/Panel.qml[12:-1]: "
            "TypeError: Cannot read property 'foreground' of null"
        )
        plugin_error = (
            "qs:///home/omarchy/.config/omarchy/plugins/demo/Panel.qml[12:-1]: "
            "TypeError: Property 'open' is not a function"
        )
        self.assertEqual(desktop.validate_log(plugin_error), [plugin_error])

    def test_desktop_log_reads_current_boot_not_script_start_time(self):
        desktop = module("desktop")
        listing = "Instance test:\n  Process ID: 42\n  Config path: /active/shell/shell.qml\n"
        with patch.object(desktop, "run", side_effect=(listing, "Shell configuration loaded")) as run, \
                patch.dict(os.environ, {"OMARCHY_PATH": "/active"}):
            self.assertEqual(desktop.current_boot_shell_log(), "Shell configuration loaded")
        self.assertEqual(
            run.call_args_list[-1].args,
            ("journalctl", "--user", "-b", "-t", "omarchy-shell", "--no-pager", "-o", "cat", "_PID=42"),
        )

    def test_desktop_ocr_matching_ignores_capitalization_only(self):
        desktop = module("desktop")
        self.assertTrue(desktop.text_visible("G shutdown", "Shutdown"))
        self.assertFalse(desktop.text_visible("System menu", "Shutdown"))

    def test_notification_ocr_crop_scales_to_right_side_panel(self):
        desktop = module("desktop")
        self.assertEqual(desktop.notification_crop_geometry(1280, 800), "420x250+860+100")
        self.assertEqual(desktop.notification_crop_geometry(1920, 1080), "630x338+1290+135")

    def test_desktop_visuals_close_existing_guest_clients(self):
        desktop = module("desktop")
        clients = '[{"address":"0x1"},{"address":""},{}]'
        with patch.object(desktop, "run", side_effect=[clients, "ok"]) as run:
            desktop.close_desktop_clients()
        self.assertEqual(
            run.call_args_list,
            [
                call("hyprctl", "clients", "-j"),
                call("hyprctl", "dispatch", 'hl.dsp.window.close({ window = "address:0x1" })'),
            ],
        )

    def test_guest_acceptance_is_project_focused(self):
        guest = (Path(__file__).parent / "vm" / "guest.sh").read_text()
        session = guest.split("session() {", 1)[1].split("\n}", 1)[0]
        self.assertLess(session.index("wait_for_shell_path"), session.rindex("wait_for_shell"))
        self.assertNotIn("acceptance-upstream", guest)
        self.assertNotIn("acceptance.d/", guest)
        self.assertIn('grim "$ARTIFACTS/stock-desktop.png"', guest)
        self.assertIn("step 'Keep acceptance session awake' omarchy toggle idle stay-awake", guest)
        self.assertIn("omarchy toggle idle allow-idle", guest)
        self.assertIn('$STATE_ROOT/bin/omarchy-spaces-agent', guest)
        self.assertIn('$wrapper waiting', guest)
        self.assertIn('Spaces agent IPC did not become ready after 15 seconds', guest)
        self.assertIn("step 'Program plans on baseline' program_plans", guest)
        self.assertIn('step "Desktop surfaces: $stage"', guest)
        self.assertEqual(guest.count("summon_menu_when_ready"), 3)
        self.assertIn('[[ $reply == ok ]] || return 1', guest)
        self.assertIn('step "Hyprland config: $stage"', guest)
        self.assertNotIn("pacman -Syu --needed --noconfirm flatpak", guest)
        desktop = (Path(__file__).parent / "vm" / "desktop.py").read_text()
        for surface in ("omarchy.weather", "omarchy.network", "omarchy.audio", "crmne.hyprmoncfg", "system-menu.png", "volume-osd.png"):
            self.assertIn(surface, desktop)
        self.assertIn('run("omarchy-shell", "shell", "hide", "omarchy.menu")', desktop)
        self.assertIn('capture_compositor_state(output, "system-menu")', desktop)
        self.assertIn("close_desktop_clients()", desktop)
        self.assertIn('workspace = "5"', desktop)
        self.assertNotIn('"omarchy.monitor"', desktop)

    def test_upgrade_rechecks_all_managed_surfaces_and_winapps_layer(self):
        guest = (Path(__file__).parent / "vm" / "guest.sh").read_text()
        post_upgrade = guest.split(
            "elif [[ $PHASE == post-upgrade && $MODE == upgrade ]]; then", 1
        )[1]
        for evidence in (
            "packages-post-upgrade-before-repeat.txt",
            "state-before-post-upgrade.json",
            "restored-menu-post-upgrade.png",
            "install winapps -y --install-only --dry-run",
            "deblob -y --dry-run",
            "checks after-upgrade-configured",
            "unittest discover",
            "Install Flatpak prerequisite after upgrade",
            "Post-upgrade program installation",
        ):
            self.assertIn(evidence, post_upgrade)
        initial = guest.split("if [[ $PHASE == initial ]]; then", 1)[1].split(
            "elif [[ $PHASE == post-upgrade", 1
        )[0]
        self.assertNotIn("install all", initial)
        self.assertNotIn("deblob -y", initial)
        self.assertIn("install all -y -d --no-progress", post_upgrade)

        workflow = (
            Path(__file__).parents[1] / ".github/workflows/omarchy-tests.yml"
        ).read_text()
        releases = json.loads((Path(__file__).parent / "vm/releases.json").read_text())
        self.assertIn(f"name: Omarchy {releases['workstation']}", workflow)
        self.assertNotIn("upgrade_from:", workflow)
        self.assertIn("push:", workflow)
        self.assertIn("mode: pinned", workflow)
        self.assertIn("mode: latest", workflow)
        self.assertIn("mode: upgrade", workflow)
        self.assertIn("run_fresh_candidate", workflow)
        self.assertIn("run_upgrade_candidate", workflow)
        self.assertIn("always() && needs.release.result == 'success'", workflow)
        self.assertIn("uses: ./.github/workflows/winapps-smoke.yml", workflow)
        self.assertIn("needs.upgrade_candidate.result", workflow)
        self.assertIn("python3 tests/vm/report.py report-input", workflow)
        self.assertIn("if: always()", workflow)
        with tempfile.TemporaryDirectory() as directory:
            report = module("report").render(Path(directory), {"BASELINE": "4.0.3", "CANDIDATE": "4.0.4"})
        for report_item in (
            "Pre-commit and Action syntax",
            "Unit and integration tests",
            "4.0.3",
            "4.0.4",
            "Fresh ISO",
            "No acceptance records available",
            "UNVERIFIED",
            "FreeRDP/Notepad/Edge",
        ):
            self.assertIn(report_item, report)

        workflows = "\n".join(
            path.read_text()
            for path in (Path(__file__).parents[1] / ".github/workflows").glob("*.yml")
        )
        for legacy in (
            "ubuntu-latest",
            "actions/upload-artifact@v4",
            "actions/download-artifact@v4",
            "actions/cache/restore@v4",
            "actions/cache/save@v4",
        ):
            self.assertNotIn(legacy, workflows)

        watcher = (
            Path(__file__).parents[1]
            / ".github/workflows/omarchy-release-check.yml"
        ).read_text()
        self.assertIn("cron: '19 6 1 * *'", watcher)
        self.assertIn("gh workflow run omarchy-tests.yml", watcher)
        self.assertIn("omarchy-release-dispatched-v2-", watcher)
        self.assertIn("# Omarchy release report", watcher)

    def test_winapps_smoke_pins_freerdp_without_linuxbrew(self):
        workflow = (
            Path(__file__).parents[1] / ".github/workflows/winapps-smoke.yml"
        ).read_text()
        self.assertNotIn("brew install", workflow)
        self.assertIn("63b948ca5cb94307fd5444ee6e73927a41ccdab4", workflow)
        self.assertIn("cmake --preset minimal-client", workflow)
        self.assertIn("-DCHANNEL_RDPECAM_CLIENT=OFF", workflow)
        self.assertIn("xfreerdp3 /version", workflow)
        for evidence in (
            "result.txt",
            "notepad.png",
            "edge.png",
            "notepad-window-title.txt",
            "edge-window-title.txt",
        ):
            self.assertIn(evidence, workflow)

        smoke = (Path(__file__).parent / "winapps/smoke.sh").read_text()
        self.assertGreaterEqual(smoke.count("/args-from:fd:3"), 2)
        self.assertIn("ci-rdp-ready", smoke)
        self.assertIn("tsdiscon", smoke)
        self.assertIn("hidef:on", smoke)
        self.assertIn("WINAPPS_AUTOLOGIN=N", smoke)
        self.assertIn("xdotool getwindowname", smoke)
        self.assertIn("cmp -s", smoke)
        self.assertNotIn("FREERDP_ASKPASS=", smoke)
        self.assertNotIn("nc -z 127.0.0.1 3389", smoke)
        self.assertEqual(smoke.count("trap cleanup EXIT"), 1)
