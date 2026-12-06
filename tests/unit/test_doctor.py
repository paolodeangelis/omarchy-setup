from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, Mock

from omarchy_setup.modules.doctor.core import _ping, active_shell_pid, collect_checks, shell_log_findings


class DoctorTests(unittest.TestCase):
    @patch("omarchy_setup.modules.doctor.core.time.sleep")
    def test_read_only_ping_retries_timeout_but_preserves_failure(self, sleep):
        timeout = (1, "omarchy-shell is not responding")
        command = ("omarchy-shell", "osd", "ping")
        runner = Mock(side_effect=[timeout, (0, "ok")])
        self.assertEqual(_ping(runner, command, {}), (0, "ok"))
        self.assertEqual(runner.call_count, 2)
        runner = Mock(return_value=timeout)
        self.assertEqual(_ping(runner, command, {}), timeout)
        self.assertEqual(runner.call_count, 3)
        runner = Mock(return_value=(1, "Target not found."))
        self.assertEqual(_ping(runner, command, {}), (1, "Target not found."))
        self.assertEqual(runner.call_count, 1)

    def test_colored_logs_preserve_real_errors(self):
        errors, known = shell_log_findings(
            "\x1b[32m  INFO\x1b[0m: Crash handling disabled.\n"
            "\x1b[33m WARN\x1b[0m: TypeError: broken theme"
        )
        self.assertEqual(errors, [" WARN: TypeError: broken theme"])
        self.assertEqual(known, ["  INFO: Crash handling disabled."])

    def test_shell_log_only_excepts_exact_known_panel_null_style_warnings(self) -> None:
        known = (
            "WARN file:///usr/share/omarchy/shell/plugins/panels/network/Panel.qml[12:-1]: "
            "TypeError: Cannot read property 'foreground' of null"
        )
        custom = (
            "WARN @services/OlioHostedBarWidget.qml[12:-1]: "
            "TypeError: Cannot read property 'sourceBar' of null"
        )
        battery = (
            "WARN file:///home/omarchy/.config/omarchy/plugins/"
            "aabulkhairov.battery-insights/Widget.qml[12:-1]: "
            "TypeError: Cannot read property 'fontFamily' of null"
        )
        media = (
            "WARN qs:///usr/share/omarchy/shell/plugins/services/media/BarWidget.qml[39:-1]: "
            "TypeError: Cannot read property 'barForeground' of null"
        )
        delayed_bar_reload = (
            "WARN scene: @plugins/bar/Bar.qml[2020:-1]: TypeError: Cannot read property "
            "'pluginBarApiFor' of undefined (exception occurred during delayed function evaluation)"
        )
        popup_card_startup = "WARN scene: @Ui/PopupCard.qml[35:3]: Unable to assign [undefined] to double"
        stock_crash_handler = "INFO: Crash handling disabled."

        suspicious, known_stock = shell_log_findings(
            f"{known}\n{custom}\n{battery}\n{media}\n{delayed_bar_reload}\n"
            f"{popup_card_startup}\n{stock_crash_handler}\n"
        )

        self.assertEqual(suspicious, [custom])
        self.assertEqual(known_stock, [
            known, battery, media, delayed_bar_reload, popup_card_startup,
            stock_crash_handler,
        ])

    def test_checks_accept_45_structured_menu_and_precise_media_bindings(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            bindings = home / ".config/omarchy/default/hypr/bindings"
            bindings.mkdir(parents=True)
            (bindings / "utilities.lua").write_text(
                'o.bind("SUPER + ESCAPE", "System menu", { menu = "system" })\n'
            )
            (bindings / "media.lua").write_text(
                'o.bind("ALT + XF86AudioRaiseVolume", "Volume", "omarchy-audio-output-volume +1")\n'
                'o.bind("ALT + XF86MonBrightnessUp", "Brightness", "omarchy-brightness-display +1%")\n'
            )

            def runner(command, environment=None):
                if command == ("quickshell", "list", "--all"):
                    return 1, "not running"
                if command[0] == "journalctl":
                    return 0, "normal startup"
                return 1, "unavailable"

            checks = {check.name: check for check in collect_checks(runner=runner, home=home)}
            self.assertTrue(checks["system menu binding"].ok)
            self.assertTrue(checks["media bindings"].ok)

    def test_checks_live_shell_and_critical_interfaces(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            bindings = home / ".config/omarchy/default/hypr/bindings"
            bindings.mkdir(parents=True)
            (bindings / "utilities.lua").write_text(
                'o.bind("SUPER + ESCAPE", "System", "omarchy-menu toggle system")\n'
            )
            (bindings / "media.lua").write_text(
                'o.bind("XF86AudioRaiseVolume", "Volume", "omarchy-audio-output-volume raise")\n'
                'o.bind("XF86MonBrightnessUp", "Brightness", "omarchy-brightness-display raise")\n'
            )
            calls = []

            def runner(command, environment=None):
                calls.append((command, environment))
                if command == ("quickshell", "list", "--all"):
                    return 0, "Instance 1\n  Process ID: 42\n  Config path: /tmp/omarchy/shell/shell.qml"
                if command == ("journalctl", "--user", "-t", "omarchy-shell", "--no-pager", "_PID=42"):
                    return 0, "normal startup"
                if command[:2] == ("omarchy-shell", "shell"):
                    return 0, "ok"
                if command[:2] == ("omarchy-shell", "osd"):
                    return 0, "ok"
                return 0, ""

            with patch("omarchy_setup.modules.doctor.core.shutil.which", side_effect=lambda name: f"/fixture/bin/{name}"):
                checks = collect_checks(runner=runner, home=home)
            by_name = {check.name: check for check in checks}
            self.assertTrue(by_name["shell IPC"].ok)
            self.assertTrue(by_name["menu IPC"].ok)
            self.assertTrue(by_name["OSD IPC"].ok)
            self.assertTrue(by_name["system menu binding"].ok)
            self.assertTrue(by_name["media bindings"].ok)
            self.assertEqual(by_name["system menu binding"].detail, str(bindings / "utilities.lua"))
            self.assertEqual(by_name["media bindings"].detail, str(bindings / "media.lua"))
            self.assertEqual(calls[1][1]["OMARCHY_PATH"], "/tmp/omarchy")
            self.assertTrue(by_name["recent shell log"].ok)

    def test_active_shell_pid_matches_the_requested_shell_instance(self) -> None:
        listing = (
            "Instance old\n  Process ID: 11\n  Config path: /tmp/old/shell/shell.qml\n"
            "Instance live\n  Process ID: 42\n  Config path: /tmp/live/shell/shell.qml\n"
        )

        self.assertEqual(active_shell_pid(listing, Path("/tmp/live")), "42")


if __name__ == "__main__":
    unittest.main()
