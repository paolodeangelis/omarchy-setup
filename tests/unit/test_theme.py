from __future__ import annotations

import tempfile
import os
import hashlib
import json
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from omarchy_setup.cli import build_parser
from omarchy_setup.modules.theme import host_integration
from omarchy_setup.modules.theme import core as theme_core

from omarchy_setup.modules.theme.core import (
    OmarchyThemeBackend,
    ThemeError,
    ThemePaths,
    apply_theme,
    configure_theme,
    restore_theme,
    run_theme,
    theme_status,
    _validate_background_metadata,
    _validate_theme_toml,
    _resolve_palette_references,
    _adapt_45_keyboard_panel,
)


class FakeBackend:
    def __init__(self) -> None:
        self.active: Path | None = None
        self.builds = 0
        self.switches: list[tuple[Path, Path]] = []
        self.restarts: list[Path] = []
        self.themes: list[str] = []
        self.hyprland_validations = 0
        self.update_hooks: list[Path] = []

    def build_blobs(self, paths: ThemePaths, destination: Path) -> None:
        self.builds += 1
        destination.mkdir(parents=True)
        (destination / "qmldir").write_text("module Caelestia.Blobs\n")
        (destination / "libcaelestia-blobsplugin.so").write_text("fake\n")

    def validate_overlay(self, overlay_shell: Path) -> None:
        if not (overlay_shell / "Ui" / "KeyboardPanel.qml").is_file():
            raise ThemeError("missing KeyboardPanel")

    def switch_shell(self, target_root: Path, previous_root: Path) -> None:
        self.switches.append((target_root, previous_root))
        self.active = target_root

    def restart_shell(self, target_root: Path) -> None:
        self.restarts.append(target_root)
        self.active = target_root

    def active_omarchy_path(self) -> Path | None:
        return self.active

    def validate_bar_plugin(self, source: Path) -> None:
        if not source.joinpath("manifest.json").is_file():
            raise ThemeError("missing bar manifest")

    def set_theme(self, name: str, *, preserve_background: bool = False) -> None:
        self.themes.append(f"{name}:{'preserve' if preserve_background else 'select'}")

    def validate_hyprland(self) -> None:
        self.hyprland_validations += 1

    def install_post_update_hook(self, source: Path) -> None:
        self.update_hooks.append(source)


class ThemeTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        repo = Path(__file__).resolve().parents[2]
        system = root / "system-omarchy"
        ui = system / "shell" / "Ui"
        ui.mkdir(parents=True)
        (ui / "KeyboardPanel.qml").write_text("stock keyboard panel\n")
        stock_bar = system / "shell" / "plugins" / "bar"
        stock_bar.mkdir(parents=True)
        stock_bar_source = (
            'Item {\n  property string position: "top"\n'
            '  function bindPluginBarApi(api) {\n'
            '    api.barSize = Qt.binding(function() { return root.barSize })\n  }\n'
            '  readonly property int barSize: vertical ? Style.bar.sizeVertical : Style.bar.sizeHorizontal\n'
            '  function applyBarConfig() {\n    position = normalizePosition(config.position)\n  }\n'
            '  component BarPanel: PanelWindow {\n    exclusiveZone: thickness\n'
            '    Item {\n      id: barStrip\n'
            '      x: root.position === "right" ? parent.width - barWindow.thickness : 0\n'
            '      y: root.position === "bottom" ? parent.height - barWindow.thickness : 0\n'
            '      width: root.vertical ? barWindow.thickness : parent.width\n'
            '      height: root.vertical ? parent.height : barWindow.thickness\n'
            '      Rectangle {\n        color: root.transparent ? "transparent" : (root.glassy ? root.glassBackground : root.background)\n'
            '      }\n    }\n  }\n}\n'
        )
        (stock_bar / "Bar.qml").write_text(stock_bar_source)
        (stock_bar / "BarModel.js").write_text("// fixture\n")
        (stock_bar / "manifest.json").write_text(json.dumps({
            "schemaVersion": 1, "id": "omarchy.bar", "name": "Bar",
            "version": "1.0.0", "author": "Omarchy", "description": "fixture",
            "kinds": ["bar"], "entryPoints": {"bar": "Bar.qml"},
        }))
        digest = hashlib.sha256(stock_bar_source.encode()).hexdigest()
        supported_bar = patch.object(theme_core, "SUPPORTED_STOCK_BAR_SHA256", {digest})
        supported_bar.start()
        self.addCleanup(supported_bar.stop)
        (ui / "PluginBarApi.qml").write_text(
            "import QtQuick\nQtObject {\n"
            "  property int barSize: 0\n"
            "  property var _releasePopout: null\n"
            "  function switchPanelFrom(owner, direction) {\n"
            "    return false\n"
            "  }\n"
            "}\n"
        )
        host_files = {
            "shell.qml": (
                'import "services"\n'
                "ShellRoot {\n  id: shell\n"
                "  property var defaultsConfig: builtinShellConfig\n"
                "  property var shellConfig: builtinShellConfig\n"
                "  // shell.json has text the shell could not use; persisting would replace it with defaults.\n"
                "  property bool userConfigUnreadable: false\n"
                "    if (\"barConfig\" in target) target.barConfig = shell.barConfigFor(manifest)\n"
                "    userConfigUnreadable = !!userText.trim() && !user\n"
                "  function persistShellConfig(nextConfig) {\n"
                "    var payload = JSON.parse(JSON.stringify(nextConfig))\n"
                "    payload.version = 1\n"
                "    shellConfig = payload\n"
                "    if (userConfigUnreadable) {\n"
                "      console.warn(\"shell.json is unreadable, not overwriting it; fix it to save bar changes\")\n"
                "      return\n"
                "    }\n"
                "    userConfigFile.setText(JSON.stringify(payload, null, 2) + \"\\n\")\n"
                "  }\n"
                "    pluginRegistry.shellConfigMutator = function(mutate) { shell.mutateShellConfig(mutate) }\n"
                "  function mutateShellConfig(mutator) {\n"
                "    var copy = JSON.parse(JSON.stringify(shellConfig || builtinShellConfig))\n"
                "    mutator(copy)\n"
                "    persistShellConfig(copy)\n"
                "  }\n"
                "      mutator(scoped)\n"
                "      if (Util.isPlainObject(scoped.bar)) config.bar = JSON.parse(JSON.stringify(scoped.bar))\n"
                "    })\n"
                "    return true\n"
                "  function updateEntryInline(moduleName, settings) {\n"
                "    var stripped = Util.canonicalWidgetId(moduleName)\n"
                "    var copy = JSON.parse(JSON.stringify(shellConfig || builtinShellConfig))\n"
                "    if (!Util.isPlainObject(copy.bar)) copy.bar = { layout: {} }\n"
                "    if (!Util.isPlainObject(copy.bar.layout)) copy.bar.layout = {}\n"
                "    if (!Array.isArray(copy.plugins)) copy.plugins = []\n\n"
                "    var sections = Util.barSections\n"
                "    var foundInLayout = false\n"
                "    var dirty = false\n"
                "    for (var s = 0; s < sections.length; s++) {\n"
                "      var arr = copy.bar.layout[sections[s]] || []\n"
                "      for (var i = 0; i < arr.length; i++) {\n"
                "        if (arr[i] && Util.canonicalWidgetId(arr[i].id) === stripped) {\n"
                "          var next = { id: stripped }\n"
                "          for (var k in settings) if (k !== \"id\") next[k] = settings[k]\n"
                "          if (JSON.stringify(arr[i]) !== JSON.stringify(next)) {\n"
                "            arr[i] = next\n"
                "            dirty = true\n"
                "          }\n"
                "          foundInLayout = true\n"
                "        }\n"
                "      }\n"
                "    }\n"
                "    if (!foundInLayout) {\n"
                "      for (var j = 0; j < copy.plugins.length; j++) {\n"
                "        if (copy.plugins[j] && copy.plugins[j].id === stripped) {\n"
                "          var pnext = { id: stripped }\n"
                "          for (var pk in settings) if (pk !== \"id\") pnext[pk] = settings[pk]\n"
                "          if (JSON.stringify(copy.plugins[j]) !== JSON.stringify(pnext)) {\n"
                "            copy.plugins[j] = pnext\n"
                "            dirty = true\n"
                "          }\n"
                "        }\n"
                "      }\n"
                "    }\n"
                "    if (!dirty) return false\n"
                "    persistShellConfig(copy)\n"
                "    return true\n"
                "  }\n"
                "    delete copy.__sourceDir\n"
                "  function barEntryConfigured(pluginId) {\n"
                "    var location = shell.pluginRegistry.findEntryLocation(shell.shellConfig, pluginId)\n"
                "    return location && location.kind === \"bar\"\n"
                "  }\n"
                "      _barEntryShellLookup: function(ownerId, moduleName) {\n"
                "  FileView {\n"
                "    id: defaultsFile\n"
                "    path: shell.defaultsPath\n"
                "  }\n"
                "  FileView {\n"
                "    id: userConfigFile\n"
                "    path: shell.userConfigPath\n"
                "    watchChanges: true\n"
                "    atomicWrites: true\n"
                "    printErrors: false\n"
                "    onLoaded: shell.applyShellConfig()\n"
                "    onLoadFailed: function(error) { shell.applyShellConfig() }\n"
                "    onFileChanged: reload()\n"
                "  }\n"
                "  Component.onCompleted: {\n"
                "    console.log(\"omarchy-shell paths\",\n"
            ),
            "services/PluginShellApi.qml": "  property var _barEntryShellLookup: null\n  function serviceFor(id) {\n",
            "Commons/Util.qml": (
                'Quickshell.execDetached(["bash", "-lc", command])\n'
                'Quickshell.execDetached(["bash", "-lc", \'exec "$@"\', "bash"].concat(argv))\n'
            ),
            "plugins/notifications/Service.qml": (
                "      readonly property var popupPlacement: NotificationLogic.popupPlacement(\n"
                "        service.barPosition, service.barClearance, Style.gapsOut)"
            ),
        }
        for name, content in host_files.items():
            target = system / "shell" / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content)
        supported = {name: {__import__("hashlib").sha256(content.encode()).hexdigest()}
                     for name, content in host_files.items()}
        for target, value in (
            ("omarchy_setup.modules.theme.host_integration.SUPPORTED", supported),
            ("omarchy_setup.modules.theme.core.SUPPORTED_PLUGIN_BAR_API_SHA256",
             {__import__("hashlib").sha256((ui / "PluginBarApi.qml").read_bytes()).hexdigest()}),
        ):
            patcher = patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        (ui / "qmldir").write_text("module qs.Ui\nKeyboardPanel 1.0 KeyboardPanel.qml\n")
        (system / "config").mkdir()
        self.paths = ThemePaths(
            repo_root=repo,
            state_root=root / "state" / "omarchy-setup",
            home=root / "home",
            system_omarchy=system,
        )
        self.backend = FakeBackend()
        self.digest = __import__("hashlib").sha256(
            (ui / "KeyboardPanel.qml").read_bytes()
        ).hexdigest()

    def test_blob_build_installs_missing_qt_shadertools_via_omarchy(self) -> None:
        package_missing = subprocess.CompletedProcess(
            args=("pacman", "-Q", "qt6-shadertools"), returncode=1, stdout="", stderr=""
        )
        package_installed = subprocess.CompletedProcess(
            args=("pacman", "-Q", "qt6-shadertools"), returncode=0,
            stdout="qt6-shadertools 6.11.2-1\n", stderr="",
        )
        with patch(
            "omarchy_setup.modules.theme.core.subprocess.run",
            side_effect=(
                package_missing,
                subprocess.CompletedProcess((), 0, stdout="core bash 5.3.3-1\n"),
                subprocess.CompletedProcess((), 0),
                package_installed,
            ),
        ) as run:
            OmarchyThemeBackend._ensure_blob_build_dependencies()

        self.assertEqual(run.call_args_list[0].args[0], ("pacman", "-Q", "qt6-shadertools"))
        self.assertEqual(
            run.call_args_list[2].args[0], ("omarchy", "pkg", "add", "qt6-shadertools")
        )
        self.assertEqual(run.call_args_list[3].args[0], ("pacman", "-Q", "qt6-shadertools"))

    def test_blob_build_bootstraps_missing_repository_database_in_one_transaction(self) -> None:
        missing = subprocess.CompletedProcess((), 1, stdout="", stderr="missing")
        installed = subprocess.CompletedProcess((), 0, stdout="qt6-shadertools 6.12.0-1\n")
        with patch(
            "omarchy_setup.modules.theme.core.subprocess.run",
            side_effect=(missing, missing, subprocess.CompletedProcess((), 0), installed),
        ) as run:
            OmarchyThemeBackend._ensure_blob_build_dependencies()

        self.assertEqual(
            run.call_args_list[2].args[0],
            ("omarchy-update-pacman", "-Sy", "--noconfirm", "--needed", "--", "qt6-shadertools"),
        )

    def test_blob_build_skips_dependency_install_when_already_present(self) -> None:
        package_installed = subprocess.CompletedProcess(
            args=("pacman", "-Q", "qt6-shadertools"), returncode=0,
            stdout="qt6-shadertools 6.11.2-1\n", stderr="",
        )
        with patch(
            "omarchy_setup.modules.theme.core.subprocess.run", return_value=package_installed
        ) as run:
            OmarchyThemeBackend._ensure_blob_build_dependencies()

        run.assert_called_once_with(
            ("pacman", "-Q", "qt6-shadertools"),
            text=True,
            capture_output=True,
            check=False,
        )

    def test_exact_46_panel_uses_runtime_validation_when_stock_fails_qmllint(self) -> None:
        shell = self.paths.state_root / "overlay-shell"
        (shell / "Ui").mkdir(parents=True)
        (shell / "services").mkdir()
        (shell / "Caelestia/Blobs").mkdir(parents=True)
        panel = shell / "Ui/KeyboardPanel.qml"
        panel.write_text("audited 4.6 adaptation")
        (shell / "services/ArtworkInfo.qml").write_text("QtObject {}")
        (shell / "Caelestia/Blobs/libcaelestia-blobsplugin.so").write_bytes(b"plugin")
        digest = __import__("hashlib").sha256(panel.read_bytes()).hexdigest()

        with patch("omarchy_setup.modules.theme.core.OMARCHY_46_ADAPTED_KEYBOARD_PANEL_SHA256", digest), patch.object(
            Path, "is_file", return_value=True
        ), patch("omarchy_setup.modules.theme.core._run", side_effect=(ThemeError("Qt regression"), "", "")) as run:
            OmarchyThemeBackend().validate_overlay(shell)

        commands = [call.args[0] for call in run.call_args_list]
        self.assertTrue(any(str(panel) in command for command in commands))
        self.assertTrue(any("ArtworkInfo.qml" in " ".join(command) for command in commands))

    def test_exact_artwork_uses_runtime_validation_when_qmllint_regresses(self) -> None:
        shell = self.paths.state_root / "overlay-shell"
        (shell / "Ui").mkdir(parents=True)
        (shell / "services").mkdir()
        (shell / "Caelestia/Blobs").mkdir(parents=True)
        (shell / "Ui/KeyboardPanel.qml").write_text("valid panel")
        artwork = shell / "services/ArtworkInfo.qml"
        artwork.write_text("audited artwork")
        (shell / "Caelestia/Blobs/libcaelestia-blobsplugin.so").write_bytes(b"plugin")
        digest = hashlib.sha256(artwork.read_bytes()).hexdigest()

        with patch("omarchy_setup.modules.theme.core.ARTWORK_INFO_SHA256", digest), patch.object(
            Path, "is_file", return_value=True
        ), patch("omarchy_setup.modules.theme.core._run", side_effect=("", ThemeError("Qt regression"), "")):
            OmarchyThemeBackend().validate_overlay(shell)

    def test_shell_shutdown_waits_until_the_old_instance_exits(self) -> None:
        root = Path("/tmp/old-omarchy")
        running = subprocess.CompletedProcess((), 0, stdout=(
            f"  Config path: {root}/shell/shell.qml\n"
        ), stderr="")
        stopped = subprocess.CompletedProcess((), 0, stdout="", stderr="")
        with patch(
            "omarchy_setup.modules.theme.core.subprocess.run",
            side_effect=(subprocess.CompletedProcess((), 0), running, stopped),
        ) as run, patch("omarchy_setup.modules.theme.core.time.sleep") as sleep:
            OmarchyThemeBackend._kill_shell(root)

        self.assertEqual(run.call_count, 3)
        sleep.assert_called_once_with(0.1)

    def test_maintenance_uses_installed_root_and_preserves_arguments_and_status(self) -> None:
        system_bin = self.paths.system_omarchy / "bin"
        system_bin.mkdir()
        for name in ("omarchy-update", "omarchy-version", "omarchy-menu"):
            command = system_bin / name
            command.write_text(
                '#!/bin/bash\n# omarchy:summary=Fixture command\n'
                'printf "%s\\n" "$OMARCHY_PATH" "${PATH%%:*}" "$@"\nexit 17\n'
            )
            command.chmod(0o755)
        with patch("omarchy_setup.modules.theme.core.SUPPORTED_KEYBOARD_PANEL_SHA256", {self.digest}):
            apply_theme(self.paths, self.backend)
        environment = dict(os.environ, OMARCHY_PATH=str(self.paths.overlay_root))
        for name in ("omarchy-update", "omarchy-version"):
            wrapper = self.paths.overlay_root / "bin" / name
            result = subprocess.run([str(wrapper), "argument with spaces", "-y"],
                                    env=environment, text=True, capture_output=True)
            self.assertEqual(result.returncode, 17)
            self.assertEqual(result.stdout.splitlines(), [str(self.paths.system_omarchy),
                             str(system_bin), "argument with spaces", "-y"])
            self.assertIn("# omarchy:summary=Fixture command", wrapper.read_text())
        self.assertTrue((self.paths.overlay_root / "bin/omarchy-menu").is_symlink())

    def test_invalid_theme_toml_is_rejected_before_activation(self) -> None:
        invalid = self.paths.state_root / "invalid-shell.toml"
        invalid.parent.mkdir(parents=True)
        invalid.write_text("background-alpha = .85\n")

        with self.assertRaisesRegex(ThemeError, "invalid theme TOML"):
            _validate_theme_toml(invalid)

    def test_backgrounds_require_matching_valid_metadata(self) -> None:
        backgrounds = self.paths.state_root / "backgrounds"
        backgrounds.mkdir(parents=True)
        (backgrounds / "painting.jpg").write_bytes(b"image")
        with self.assertRaisesRegex(ThemeError, "metadata is missing"):
            _validate_background_metadata(backgrounds)

        (backgrounds / "painting.json").write_text(
            __import__("json").dumps({
                "schema_version": 1,
                "title": "Painting",
                "artist": "Artist",
                "date": "1900",
                "medium": "Oil on canvas",
                "collection": "Collection",
                "source_name": "Museum",
                "source_url": "https://example.test/painting",
                "rights": "Public domain",
                "identification": "verified",
            })
        )
        _validate_background_metadata(backgrounds)

    def test_shell_palette_references_are_resolved_and_validated(self) -> None:
        rendered = _resolve_palette_references(
            '[bar]\nbackground = "palette.dark_background"\ntext = "palette.foreground"\n',
            'dark_background = "#0C1224"\nforeground = "#cdd6f4"\n',
        )
        self.assertEqual(
            __import__("tomllib").loads(rendered)["bar"],
            {"background": "#0C1224", "text": "#cdd6f4"},
        )
        with self.assertRaisesRegex(ThemeError, "palette.missing"):
            _resolve_palette_references(
                '[bar]\nbackground = "palette.missing"\n',
                'background = "#111932"\n',
            )

    def test_apply_is_idempotent_and_restore_is_reversible(self) -> None:
        with patch(
            "omarchy_setup.modules.theme.core.SUPPORTED_KEYBOARD_PANEL_SHA256",
            {self.digest},
        ):
            self.assertEqual(apply_theme(self.paths, self.backend), "applied")
            self.assertEqual(theme_status(self.paths, self.backend), "fixed bar active and compatible")
            self.assertTrue((self.paths.overlay_shell / "Ui" / "KeyboardPanel.qml").is_file())
            self.assertIn(
                "property var barMargins:",
                (self.paths.overlay_shell / "Ui" / "PluginBarApi.qml").read_text(),
            )
            self.assertIn(
                "function reportPopoutGeometry(",
                (self.paths.overlay_shell / "Ui" / "PluginBarApi.qml").read_text(),
            )
            self.assertIn(
                'export PATH="$OMARCHY_PATH/bin:$PATH"',
                self.paths.uwsm_override.read_text(),
            )

            self.assertEqual(apply_theme(self.paths, self.backend), "already applied")
            self.assertEqual(self.backend.builds, 1)

            state = __import__("json").loads(self.paths.state_file.read_text())
            state["overlay_input_sha256"] = "stale"
            self.paths.state_file.write_text(__import__("json").dumps(state))
            self.assertEqual(apply_theme(self.paths, self.backend), "applied")
            self.assertEqual(self.backend.builds, 2)

            self.assertEqual(restore_theme(self.paths, self.backend), "restored")
            self.assertEqual(self.backend.active, self.paths.system_omarchy)
            self.assertFalse(self.paths.uwsm_override.exists())

    def test_45_panel_keeps_native_lazy_content_and_morph_with_liquid_surface(self) -> None:
        source = (
            "import QtQuick\nimport qs.Commons as Commons\n"
            "PanelWindow {\n  id: root\n"
            "  property int gap: Style.gapsOut  // distance between bar edge and panel\n"
            "  property bool focusPrimed: false\n"
            "  readonly property real _barStripSize: bar ? barThickness + gap : 0\n"
            "  readonly property real availableCardWidth: screenW > 0\n"
            "    ? Math.max(120, screenW - ((barPos === \"left\" || barPos === \"right\") ? barThickness + gap + margin : margin * 2))\n    : 0\n"
            "  readonly property real availableCardHeight: screenH > 0\n"
            "    ? Math.max(120, screenH - ((barPos === \"top\" || barPos === \"bottom\") ? barThickness + gap + margin : margin * 2))\n    : 0\n"
            "  readonly property real barThickness: !bar ? 0\n"
            "    : (typeof bar.barSizeFor === \"function\" && screen ? bar.barSizeFor(screen.name) : bar.barSize)\n"
            "  function geometry() {\n"
            "    var x = barPos === \"left\" ? barThickness + gap : screenW - barThickness - contentWidth - gap\n"
            "      x = barThickness + gap\n"
            "      x = screenW - barThickness - contentWidth - gap\n"
            "    var y = barPos === \"bottom\" ? screenH - barThickness - drawnHeight - gap : barThickness + gap\n"
            "    y = screenH - barThickness - drawnHeight - gap\n"
            "      y = barThickness + gap\n  }\n"
            "  property Component content: null\n"
            "  property rect morphFrom: Qt.rect(0, 0, 0, 0)\n"
            "  BorderSurface {\n    id: card\n"
            "    color: Commons.Color.popups.background\n"
            "    borderSpec: root.borderSpec\n  }\n}\n"
        )

        adapted = _adapt_45_keyboard_panel(source)

        self.assertIn("import Caelestia.Blobs", adapted)
        self.assertIn("property Component content: null", adapted)
        self.assertIn("property rect morphFrom:", adapted)
        self.assertIn("BlobGroup {", adapted)
        self.assertIn('color: root.liquidEnabled ? "transparent"', adapted)
        self.assertIn("barEdgeMargin + barThickness + gap", adapted)
        self.assertIn("y: root.barEdgeMargin + root.barThickness", adapted)
        self.assertIn("y: -root.barThickness", adapted)

    def test_45_notification_service_uses_olio_placement_with_stock_fallback(self) -> None:
        service = self.paths.system_omarchy / "shell/plugins/notifications/Service.qml"
        service.write_text(
            "  function marginsFor(screenName) {\n"
            "    return Delivery.deckMargins(barPosition, Delivery.barThickness(barRef, screenName, defaultBarSize), Style.gapsOut)\n"
            "  }\n"
        )
        supported = dict(host_integration.SUPPORTED)
        supported["plugins/notifications/Service.qml"] = {
            __import__("hashlib").sha256(service.read_bytes()).hexdigest()
        }
        with patch.object(host_integration, "SUPPORTED", supported), patch(
            "omarchy_setup.modules.theme.core.SUPPORTED_KEYBOARD_PANEL_SHA256", {self.digest}
        ):
            apply_theme(self.paths, self.backend)

        overlay_service = self.paths.overlay_shell / "plugins/notifications/Service.qml"
        self.assertIn("barRef.notificationPlacement.margins", overlay_service.read_text())
        self.assertIn("return Delivery.deckMargins", overlay_service.read_text())
        self.assertNotIn("notificationPlacement", service.read_text())

    def test_45_popup_card_tolerates_legacy_plugin_bar_without_size(self) -> None:
        popup = self.paths.system_omarchy / "shell" / "Ui" / "PopupCard.qml"
        popup.write_text(
            'readonly property real barThickness: !bar ? 0\n'
            '    : (typeof bar.barSizeFor === "function" && popupScreen ? bar.barSizeFor(popupScreen.name) : bar.barSize)\n'
        )
        with patch("omarchy_setup.modules.theme.core.OMARCHY_45_KEYBOARD_PANEL_SHA256", self.digest), patch(
            "omarchy_setup.modules.theme.core.SUPPORTED_KEYBOARD_PANEL_SHA256", {self.digest}
        ), patch(
            "omarchy_setup.modules.theme.core.SUPPORTED_POPUP_CARD_SHA256",
            {__import__("hashlib").sha256(popup.read_bytes()).hexdigest()},
        ), patch("omarchy_setup.modules.theme.core._adapt_45_keyboard_panel", return_value="adapted\n"):
            apply_theme(self.paths, self.backend)

        self.assertIn("Number(typeof bar.barSizeFor", (self.paths.overlay_shell / "Ui" / "PopupCard.qml").read_text())

    def test_unknown_keyboard_panel_is_rejected_before_activation(self) -> None:
        with self.assertRaisesRegex(ThemeError, "not a validated Omarchy version"):
            apply_theme(self.paths, self.backend)
        self.assertEqual(self.backend.switches, [])
        self.assertFalse(self.paths.uwsm_override.exists())

    def test_host_change_is_rejected_even_when_overlay_would_be_reused(self) -> None:
        with patch("omarchy_setup.modules.theme.core.SUPPORTED_KEYBOARD_PANEL_SHA256", {self.digest}):
            apply_theme(self.paths, self.backend)
            before = self.paths.state_file.read_bytes()
            old_shell = (self.paths.overlay_shell / "shell.qml").read_bytes()
            source = self.paths.system_omarchy / "shell" / "services" / "PluginShellApi.qml"
            source.write_text(source.read_text() + "// upstream changed\n")
            with self.assertRaisesRegex(ThemeError, "unvalidated Omarchy host interface"):
                apply_theme(self.paths, self.backend)
            self.assertEqual(self.paths.state_file.read_bytes(), before)
            self.assertEqual((self.paths.overlay_shell / "shell.qml").read_bytes(), old_shell)
            self.assertEqual(self.backend.builds, 1)
            self.assertEqual(len(self.backend.switches), 1)

    def test_host_patch_is_scoped_and_keeps_stock_toast_fallback(self) -> None:
        with patch("omarchy_setup.modules.theme.core.SUPPORTED_KEYBOARD_PANEL_SHA256", {self.digest}):
            apply_theme(self.paths, self.backend)
        overlay = self.paths.overlay_shell
        host = (overlay / "shell.qml").read_text()
        self.assertNotIn("OlioHostedWidgets", host)
        self.assertNotIn("createBarWidget", host)
        self.assertIn("ArtworkInfo { }", host)
        self.assertTrue((overlay / "services" / "ArtworkInfo.qml").is_file())
        self.assertTrue((overlay / "services" / "ArtworkInfoIcon.svg").is_file())
        self.assertFalse((overlay / "services" / "ShellConfigStore.qml").exists())
        self.assertIn("persistShellConfig", host)
        self.assertNotIn("shellConfigStore", host)
        self.assertNotIn("delete copy.__sourceDir", host)
        util = (overlay / "Commons" / "Util.qml").read_text()
        self.assertNotIn('"-lc"', util)
        self.assertIn('["bash", "-c", command]', util)
        service = (overlay / "plugins/notifications/Service.qml").read_text()
        self.assertIn("notificationPlacement !== undefined", service)
        self.assertIn(": NotificationLogic.popupPlacement(", service)
        self.assertNotIn("notificationPlacement", (self.paths.system_omarchy / "shell/plugins/notifications/Service.qml").read_text())
        self.assertEqual(host.count("blockLoading: true"), 2)
        self.assertIn("shell.loadDefaults(defaultsFile.text())", host)
        self.assertNotIn("userConfigLoaded", host)

    def test_empty_uwsm_placeholder_is_reclaimed_but_foreign_content_is_not(self) -> None:
        self.paths.uwsm_override.parent.mkdir(parents=True)
        self.paths.uwsm_override.write_text("")
        with patch(
            "omarchy_setup.modules.theme.core.SUPPORTED_KEYBOARD_PANEL_SHA256",
            {self.digest},
        ):
            self.assertEqual(apply_theme(self.paths, self.backend), "applied")

        restore_theme(self.paths, self.backend)
        self.paths.uwsm_override.write_text("export UNRELATED=value\n")
        with self.assertRaisesRegex(ThemeError, "refusing to replace unrelated UWSM file"):
            apply_theme(self.paths, self.backend)

    def test_bar_styles_install_managed_sources_and_switch_shells(self) -> None:
        shell_config = self.paths.shell_config
        shell_config.parent.mkdir(parents=True)
        shell_config.write_text('{"idle": {"lock": 300}, "bar": {"transparent": true}}\n')

        with patch(
            "omarchy_setup.modules.theme.core.SUPPORTED_KEYBOARD_PANEL_SHA256",
            {self.digest},
        ):
            result = configure_theme(self.paths, self.backend, "floating")
        self.assertIn("floating bar configured", result)
        self.assertEqual(self.paths.user_theme.resolve(), self.paths.rendered_theme_assets.resolve())
        floating_shell = __import__("tomllib").loads(
            self.paths.user_theme.joinpath("shell.toml").read_text()
        )
        source_shell = __import__("tomllib").loads(
            self.paths.theme_assets.joinpath("shell.toml").read_text()
        )
        palette = __import__("tomllib").loads(
            self.paths.theme_assets.joinpath("colors.toml").read_text()
        )
        self.assertEqual(floating_shell["bar"]["background-alpha"], source_shell["bar"]["background-alpha"])
        self.assertEqual(floating_shell["popups"]["background-alpha"], source_shell["popups"]["background-alpha"])
        self.assertEqual(floating_shell["bar"]["background"], palette["dark_background"])
        self.assertEqual(floating_shell["popups"]["background"], palette["dark_background"])
        self.assertEqual(self.paths.user_bar_config.resolve(), self.paths.bar_config.resolve())
        self.assertEqual(self.paths.user_hypr_looknfeel.resolve(), self.paths.hypr_looknfeel_source.resolve())
        config = __import__("json").loads(shell_config.read_text())
        self.assertEqual(config["idle"]["lock"], 300)
        self.assertEqual(config["bar"]["id"], "omarchy.bar")
        self.assertEqual(config["bar"]["position"], "top")
        self.assertEqual(config["bar"]["style"], "floating")
        self.assertEqual(config["bar"]["centerAnchor"], "omarchy.clock")
        self.assertFalse(config["bar"]["transparent"])
        self.assertEqual(self.backend.active, self.paths.overlay_root)
        self.assertEqual(self.backend.update_hooks, [self.paths.post_update_hook])

        with patch(
            "omarchy_setup.modules.theme.core.SUPPORTED_KEYBOARD_PANEL_SHA256",
            {self.digest},
        ):
            result = configure_theme(self.paths, self.backend, "fixed")
        self.assertIn("fixed bar configured", result)
        self.assertEqual(self.backend.active, self.paths.overlay_root)
        self.assertEqual(self.backend.update_hooks, [self.paths.post_update_hook] * 2)
        fixed_shell = __import__("tomllib").loads(
            self.paths.user_theme.joinpath("shell.toml").read_text()
        )
        fixed_override = __import__("tomllib").loads(
            self.paths.theme_assets.joinpath("shell-fixed.toml").read_text()
        )
        self.assertEqual(fixed_shell["bar"]["background-alpha"], fixed_override["bar"]["background-alpha"])
        self.assertEqual(fixed_shell["popups"]["background-alpha"], fixed_override["popups"]["background-alpha"])
        self.assertEqual(len(self.backend.themes), 2)
        self.assertEqual(self.backend.restarts, [self.paths.overlay_root])
        config = __import__("json").loads(shell_config.read_text())
        self.assertEqual(config["bar"]["style"], "fixed")
        self.assertGreaterEqual(self.backend.hyprland_validations, 2)

    def test_same_mode_theme_change_restarts_existing_overlay(self) -> None:
        self.paths.shell_config.parent.mkdir(parents=True)
        self.paths.shell_config.write_text('{"bar": {"transparent": false}}\n')

        with patch(
            "omarchy_setup.modules.theme.core.SUPPORTED_KEYBOARD_PANEL_SHA256",
            {self.digest},
        ):
            configure_theme(self.paths, self.backend, "fixed")
            state = __import__("json").loads(self.paths.state_file.read_text())
            state["theme_assets_sha256"] = "stale"
            self.paths.state_file.write_text(__import__("json").dumps(state))

            result = configure_theme(self.paths, self.backend, "fixed")

        self.assertIn("shell restarted", result)
        self.assertEqual(self.backend.restarts, [self.paths.overlay_root])
        self.assertEqual(len(self.backend.themes), 2)

    def test_theme_defaults_to_fixed_and_accepts_floating(self) -> None:
        fixed = build_parser().parse_args(["theme", "-y"])
        floating = build_parser().parse_args(["theme", "bar-floating", "-y"])
        stock = build_parser().parse_args(["theme", "bar-stock", "-y"])

        self.assertEqual(fixed.action, "bar-fixed")
        self.assertEqual(floating.action, "bar-floating")
        self.assertEqual(stock.action, "bar-stock")

    def test_restore_selects_the_stock_bar_and_removes_olio_style(self) -> None:
        self.paths.shell_config.parent.mkdir(parents=True)
        self.paths.shell_config.write_text('{"bar": {"id": "olio.bar", "style": "floating"}}\n')
        self.paths.current_theme_name.parent.mkdir(parents=True)
        self.paths.current_theme_name.write_text("olio-su-silicio\n")

        result = run_theme(
            "bar-stock", paths=self.paths, backend=self.backend, assume_yes=True,
            dry_run=False, stdin=__import__("io").StringIO(),
            stdout=__import__("io").StringIO(), progress=False,
        )

        self.assertEqual(result, 0)
        config = __import__("json").loads(self.paths.shell_config.read_text())
        self.assertEqual(config["bar"]["id"], "omarchy.bar")
        self.assertNotIn("style", config["bar"])
        self.assertEqual(self.paths.current_theme_name.read_text(), "olio-su-silicio\n")

    def test_failed_activation_restores_existing_user_files(self) -> None:
        self.paths.user_theme.mkdir(parents=True)
        self.paths.user_theme.joinpath("original-theme").write_text("keep\n")
        self.paths.user_bar_plugin.mkdir(parents=True)
        self.paths.user_bar_plugin.joinpath("original-plugin").write_text("keep\n")
        self.paths.user_hypr_looknfeel.parent.mkdir(parents=True)
        self.paths.user_hypr_looknfeel.write_text("original look and feel\n")
        self.paths.shell_config.parent.mkdir(parents=True, exist_ok=True)
        original_shell = '{"bar": {"id": "original.bar"}}\n'
        self.paths.shell_config.write_text(original_shell)

        def fail_theme(_name: str, *, preserve_background: bool = False) -> None:
            raise ThemeError("theme activation failed")

        self.backend.set_theme = fail_theme  # type: ignore[method-assign]
        with self.assertRaisesRegex(ThemeError, "activation failed"):
            configure_theme(self.paths, self.backend, "floating")

        self.assertFalse(self.paths.user_theme.is_symlink())
        self.assertTrue(self.paths.user_theme.joinpath("original-theme").is_file())
        self.assertFalse(self.paths.user_bar_plugin.is_symlink())
        self.assertTrue(self.paths.user_bar_plugin.joinpath("original-plugin").is_file())
        self.assertEqual(self.paths.user_hypr_looknfeel.read_text(), "original look and feel\n")
        self.assertEqual(self.paths.shell_config.read_text(), original_shell)


if __name__ == "__main__":
    unittest.main()
