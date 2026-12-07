import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from tests.vm import checksum_policy as policy
from tests.vm.report import acceptance_failed, render


class ChecksumPolicyTests(unittest.TestCase):
    def test_unknown_interface_is_rejected(self):
        for source in ('changed', policy.MISMATCH * 2):
            with self.assertRaisesRegex(RuntimeError, 'interface changed'):
                policy.adapt(source)

    def test_workstation_and_root_are_rejected(self):
        for uid, hostname in ((1000, 'workstation'), (0, 'omarchy-vm')):
            with patch.object(policy.os, 'geteuid', return_value=uid), \
                    patch.object(policy.socket, 'gethostname', return_value=hostname):
                with self.assertRaisesRegex(RuntimeError, 'disposable'):
                    policy.require_guest()
        for manifest, virtualized in ((False, True), (True, False)):
            with patch.object(policy.os, 'geteuid', return_value=1000), \
                    patch.object(policy.socket, 'gethostname', return_value='omarchy-vm'), \
                    patch.object(policy.Path, 'is_file', return_value=manifest), \
                    patch.object(policy.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0 if virtualized else 1)):
                with self.assertRaisesRegex(RuntimeError, 'disposable'):
                    policy.require_guest()

    def test_report_records_hashes_without_failing_compatibility(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch.object(policy, 'REPORT', root / 'source-checksums.jsonl'):
                policy.record('example', 'https://example.org/app', 'sha256', 'abc', 'def')
            result = render(root, {})
            self.assertIn('Unverified package sources', result)
            self.assertIn('| example | https://example.org/app | sha256 | abc | def |', result)
            self.assertFalse(acceptance_failed(root))

    @unittest.skipUnless(shutil.which('makepkg'), 'actual makepkg requires Arch/Omarchy')
    def test_real_makepkg_warns_only_for_mismatch_and_preserves_errors(self):
        # Download verification only: no installation or host package changes.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            library = root / 'library'
            shutil.copytree('/usr/share/makepkg', library)
            checker = library / 'integrity/verify_checksum.sh'
            original = checker.read_text()
            (root / 'payload.txt').write_text('fixture')
            actual = hashlib.sha256(b'fixture').hexdigest()
            recipe = ("pkgname=fixture\npkgver=1\npkgrel=1\narch=('any')\n"
                      "source=('payload.txt')\nsha256sums=('" + '0' * 64 + "')\n")
            (root / 'PKGBUILD').write_text(recipe)
            reporter = root / 'reporter.py'
            reporter.write_text('import json,sys\nfrom pathlib import Path\n'
                                'Path("record.json").write_text(json.dumps(sys.argv[1:]))\n')
            env = dict(os.environ, MAKEPKG_LIBRARY=str(library),
                       OMARCHY_CI_CHECKSUM_REPORTER=str(reporter), LC_ALL='C')
            def verify():
                return subprocess.run(['makepkg', '--verifysource', '--noconfirm'],
                                      cwd=root, env=env, capture_output=True, text=True)
            self.assertNotEqual(verify().returncode, 0)
            checker.write_text(policy.adapt(original))
            result = verify()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads((root / 'record.json').read_text()),
                             ['record', 'fixture', 'payload.txt', 'sha256', '0' * 64, actual])
            (root / 'record.json').unlink()
            (root / 'PKGBUILD').write_text(recipe.replace('0' * 64, actual))
            self.assertEqual(verify().returncode, 0)
            self.assertFalse((root / 'record.json').exists())
            (root / 'payload.txt.asc').write_text('invalid signature')
            (root / 'PKGBUILD').write_text(recipe.replace(
                "source=('payload.txt')", "source=('payload.txt' 'payload.txt.asc')"
            ).replace("sha256sums=('", "sha256sums=('SKIP' '"))
            self.assertNotEqual(verify().returncode, 0, 'Signature failure must remain fatal')
            (root / 'PKGBUILD').write_text(recipe)
            reporter.write_text('raise SystemExit(7)\n')
            self.assertNotEqual(verify().returncode, 0, 'Failed reporting must not bypass verification')
            (root / 'PKGBUILD').write_text(recipe.replace('payload.txt', 'missing.txt'))
            self.assertNotEqual(verify().returncode, 0)
            (root / 'PKGBUILD').write_text(recipe.replace("sha256sums=('", "sha256sums=('extra' '"))
            self.assertNotEqual(verify().returncode, 0)


if __name__ == '__main__':
    unittest.main()
