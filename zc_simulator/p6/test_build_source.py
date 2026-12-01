"""A P6 archive must follow the selected branch and its pinned submodule."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).with_name('build_source.py')


class SourceRevisionTest(unittest.TestCase):
    def test_main_archive_ignores_checkout_and_pins_submodule(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / 'simulator'
            model = repo / 'riscv-isa-sim/smart_model'
            model.mkdir(parents=True)

            def git(directory, *args):
                return subprocess.check_output(['git', '-C', str(directory), *args],
                                               text=True, stderr=subprocess.PIPE).strip()

            def initialize(directory):
                git(directory, 'init', '-b', 'main')
                git(directory, 'config', 'user.name', 'Local build test')
                git(directory, 'config', 'user.email', 'test@example.invalid')

            initialize(model)
            (model / 'model.txt').write_text('pinned model\n')
            git(model, 'add', '.')
            git(model, 'commit', '-m', 'pinned')
            pinned_model = git(model, 'rev-parse', 'HEAD')
            initialize(repo)
            (repo / 'selected.txt').write_text('main source\n')
            git(repo, 'add', 'selected.txt')
            git(repo, 'update-index', '--add', '--cacheinfo',
                '160000,' + pinned_model + ',riscv-isa-sim/smart_model')
            git(repo, 'commit', '-m', 'main baseline')
            pinned_main = git(repo, 'rev-parse', 'HEAD')
            git(repo, 'checkout', '-b', 'other')
            (repo / 'selected.txt').write_text('other branch\n')
            git(repo, 'add', 'selected.txt')
            git(repo, 'commit', '-m', 'other branch')
            (model / 'model.txt').write_text('newer checkout\n')
            git(model, 'add', '.')
            git(model, 'commit', '-m', 'newer checkout')
            (repo / 'untracked.txt').write_text('must stay outside archive\n')
            before = git(repo, 'status', '--porcelain')
            for revision in ('main', pinned_main):
                work = root / ('named' if revision == 'main' else 'explicit')
                command = [sys.executable, str(SCRIPT), '--simulator', str(repo),
                           '--work', str(work), '--snapshot-only']
                if revision:
                    command += ['--revision', revision]
                subprocess.run(command, check=True, capture_output=True, text=True)
                meta = json.loads((work / 'source.json').read_text())
                self.assertEqual(meta['simulator']['commit'], pinned_main)
                self.assertEqual(meta['smart_model']['commit'], pinned_model)
                self.assertEqual((work / 'source/selected.txt').read_text(), 'main source\n')
                self.assertEqual((work / 'source/riscv-isa-sim/smart_model/model.txt').read_text(),
                                 'pinned model\n')
                self.assertFalse((work / 'source/untracked.txt').exists())
                self.assertEqual(git(repo, 'status', '--porcelain'), before)
                self.assertEqual(git(repo, 'branch', '--show-current'), 'other')
            work = root / 'invalid'
            result = subprocess.run([sys.executable, str(SCRIPT), '--simulator', str(repo),
                                     '--revision', 'missing-branch', '--work', str(work),
                                     '--snapshot-only'], capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(work.exists())


if __name__ == '__main__':
    unittest.main()
