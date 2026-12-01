"""Exercise real Git export, incremental ancestry and checkout protection."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import export_simulator_patch as exporter


class SimulatorExportTest(unittest.TestCase):
    def test_patch_roundtrip_and_incremental_history_preserve_original_checkout(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / 'simulator'
            repo.mkdir()

            def git(directory, *args):
                return subprocess.check_output(['git', '-C', str(directory), *args],
                                               text=True, stderr=subprocess.PIPE).strip()

            git(repo, 'init', '-b', 'liard_qemu_pcie')
            git(repo, 'config', 'user.name', 'Export test')
            git(repo, 'config', 'user.email', 'export@example.invalid')
            name = 'spike_main/spike.cc'
            original = repo / 'riscv-isa-sim' / name
            original.parent.mkdir(parents=True)
            original.write_text('native baseline\n')
            git(repo, 'add', '.')
            git(repo, 'commit', '-m', 'native baseline')
            base = git(repo, 'rev-parse', 'HEAD')
            (repo / 'untracked').write_text('software work\n')
            before = git(repo, 'status', '--porcelain')
            index = git(repo, 'write-tree')

            work = root / 'build'
            source = work / 'source/riscv-isa-sim'
            (source / name).parent.mkdir(parents=True)
            header = source / 'spike_main/spike_shared_memory.h'
            header.write_text('shared header\n')
            (work / 'source.json').write_text(json.dumps(
                {'simulator': {'source': str(repo), 'commit': base}}))
            for layer in ('dispatch', 'pcie', 'mailbox', 'legacy-completion'):
                (work / ('p6-' + layer + '-adapter.json')).write_text(
                    json.dumps({'installed_sha256': {}}))
            (work / 'p6-adapter.json').write_text(json.dumps(
                {'header_sha256': exporter.digest(header)}))

            def update_source(text):
                (source / name).write_text(text)
                (work / 'p6-hardware-adapter.json').write_text(json.dumps(
                    {'installed_sha256': {
                        name: exporter.digest(source / name),
                        'spike_main/spike_shared_memory.h': exporter.digest(header)}}))
                (work / 'build-result.json').write_text(json.dumps(
                    {'build_exit_code': 0, 'files': {
                        'source/riscv-isa-sim/' + name: exporter.digest(source / name)}}))

            output = root / 'p6.patch'
            with patch.object(exporter, 'REPO', repo):
                update_source('first P6 integration\n')
                first = exporter.export(work, output, 'p6/integration')
                self.assertEqual(git(repo, 'rev-parse', first['commit'] + '^'), base)
                self.assertEqual(exporter.export(work, output, 'p6/integration'), first)
                # A final formatting layer may supersede the shared-DDR header.
                header.write_text('formatted shared header\n')
                update_source('second P6 integration\n')
                with self.assertRaisesRegex(ValueError, 'different content'):
                    exporter.export(work, output, 'p6/integration')
                second = exporter.export(work, output, 'p6/integration', update_branch=True)
                self.assertEqual(git(repo, 'rev-parse', second['commit'] + '^'), first['commit'])
                self.assertEqual(git(repo, 'branch', '--show-current'), 'liard_qemu_pcie')
                self.assertEqual(git(repo, 'status', '--porcelain'), before)
                self.assertEqual(git(repo, 'write-tree'), index)
                self.assertEqual(original.read_text(), 'native baseline\n')
                # Apply the complete exported mail series in a separate real clone.
                clone = root / 'software'
                subprocess.run(['git', 'clone', '-q', str(repo), str(clone)], check=True)
                git(clone, 'config', 'user.name', 'Software test')
                git(clone, 'config', 'user.email', 'software@example.invalid')
                git(clone, 'am', str(output))
                self.assertEqual(git(clone, 'rev-parse', 'HEAD^{tree}'),
                                 git(repo, 'rev-parse', second['commit'] + '^{tree}'))
                git(repo, 'switch', 'p6/integration')
                update_source('third P6 integration\n')
                with self.assertRaisesRegex(ValueError, 'checked out'):
                    exporter.export(work, output, 'p6/integration', update_branch=True)


if __name__ == '__main__':
    unittest.main()
