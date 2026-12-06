"""Focused contracts for the stock-derived Olio shell integration."""
from pathlib import Path
import unittest

from omarchy_setup.modules.theme.core import _adapt_stock_bar


ROOT = Path(__file__).resolve().parents[2]


class ThemeHostTests(unittest.TestCase):
    def test_shell_config_uses_reviewed_blocking_read_guard(self):
        host = (ROOT / "src/omarchy_setup/modules/theme/host_integration.py").read_text()
        self.assertNotIn("OlioHostedWidgets", host)
        self.assertNotIn("createBarWidget", host)
        self.assertEqual(host.count('"    blockLoading: true\\n"'), 2)
        self.assertIn("shell.loadDefaults(defaultsFile.text())", host)
        self.assertIn("property int userConfigLoadError: FileViewError.Success", host)
        self.assertIn("userConfigLoadError !== FileViewError.FileNotFound", host)
        self.assertIn("shell.userConfigLoadError = error", host)

    def test_stock_bar_adapter_changes_only_olio_presentation_contracts(self):
        source = (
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
        adapted = _adapt_stock_bar(source)
        self.assertIn('requestedStyle = config.style === "floating"', adapted)
        self.assertIn("readonly property var barMargins", adapted)
        self.assertIn("readonly property var notificationPlacement", adapted)
        self.assertIn("exclusiveZone: thickness + root.islandEdgeMargin", adapted)
        self.assertIn("radius: root.islandRadius", adapted)
        self.assertIn('api.barMargins = Qt.binding(function() { return root.barMargins })', adapted)


if __name__ == "__main__":
    unittest.main()
