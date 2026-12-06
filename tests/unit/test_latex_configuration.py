import tempfile
import unittest
from pathlib import Path

from omarchy_setup.modules.programs.core import ProgramPaths, _configure_latex_editor


class LatexConfigurationTests(unittest.TestCase):
    def test_preserves_options_backs_up_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            paths = ProgramPaths(root / "data", root / ".bashrc", root / "config")
            target = root / "config/nvim/lua/config/options.lua"
            target.parent.mkdir(parents=True)
            original = 'vim.opt.number = true\nvim.g.vimtex_view_method = "general"\n'
            target.write_text(original)
            _configure_latex_editor(paths)
            first = target.read_bytes()
            _configure_latex_editor(paths)
            self.assertEqual(target.read_bytes(), first)
            self.assertIn('vim.opt.number = true', target.read_text())
            self.assertEqual(target.read_text().count('vim.g.vimtex_view_method'), 1)
            self.assertIn('"zathura"', target.read_text())
            self.assertEqual(target.with_name('options.lua.omarchy-setup.bak').read_text(), original)
