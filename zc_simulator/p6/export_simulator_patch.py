#!/usr/bin/env python3
"""Export verified P6 sources as a local simulator branch and Git mail patch.

The simulator checkout and its index are left untouched. Existing integration
branches advance only when --update-branch is explicitly selected.
This is an internal integration artifact, not a QEMU upstream contribution.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile

from model_paths import BUILD

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def export(work, output, branch, update_branch=False):
    work = work.resolve()
    meta = json.loads((work / 'source.json').read_text())
    simulator = Path(meta['simulator']['source'])
    base = meta['simulator']['commit']
    source = work / 'source'
    installed = {}
    for layer in ('dispatch', 'pcie', 'mailbox', 'legacy-completion', 'hardware'):
        name = ('p6-legacy-completion-adapter.json' if layer == 'legacy-completion'
                else 'p6-' + layer + '-adapter.json')
        installed.update(json.loads((work / name).read_text())['installed_sha256'])
    installed['spike_main/spike_shared_memory.h'] = json.loads(
        (work / 'p6-adapter.json').read_text())['header_sha256']
    files = ['riscv-isa-sim/' + name for name in sorted(installed)]
    for name, expected in installed.items():
        if digest(source / 'riscv-isa-sim' / name) != expected:
            raise ValueError('source differs from installed adapter: ' + name)
    build = json.loads((work / 'build-result.json').read_text())
    if build['build_exit_code'] or any(digest(work / name) != expected
                                      for name, expected in build['files'].items()):
        raise ValueError('build artifacts differ from successful build record')

    def git(*args, env=None, input=None):
        return subprocess.check_output(['git', '-C', str(simulator), *args],
                                       env=env, input=input, text=True).strip()

    git('check-ref-format', '--branch', branch)
    ref = 'refs/heads/' + branch
    old = subprocess.run(['git', '-C', str(simulator), 'rev-parse', '--verify', ref],
                         text=True, capture_output=True)
    old_commit = old.stdout.strip() if old.returncode == 0 else None
    with tempfile.TemporaryDirectory(prefix='p6-export-') as tmp:
        env = {**os.environ, 'GIT_INDEX_FILE': str(Path(tmp) / 'index')}
        git('read-tree', base, env=env)
        git('--work-tree=' + str(source), 'add', '--', *files, env=env)
        tree = git('write-tree', env=env)
        if old_commit:
            git('merge-base', '--is-ancestor', base, old_commit)
        changed = not old_commit or git('rev-parse', old_commit + '^{tree}') != tree
        if old_commit and changed:
            if not update_branch:
                raise ValueError('existing branch has different content; use --update-branch or a new --branch')
            if 'branch ' + ref in git('worktree', 'list', '--porcelain').splitlines():
                raise ValueError('integration branch is checked out; switch away before exporting')
        if not changed:
            commit = old_commit
        else:
            # Use this QEMU workspace's configured identity, not simulator's author.
            identity = {}
            for key in ('name', 'email'):
                identity[key] = subprocess.check_output(
                    ['git', '-C', str(REPO), 'config', 'user.' + key], text=True).strip()
            message = ('P6: integrate multi-die QEMU adapters on liard baseline\n\n'
                       'Keep native PCIe/shared-DDR/mailbox behavior when P6 is disabled.\n'
                       'Add opt-in P6 shared memory, dispatch, PCIe and per-die IRQ hooks.\n\n'
                       'Internal local integration; prepared with AI assistance.\n'
                       'Not intended for submission to QEMU upstream.\n')
            commit = git('-c', 'user.name=' + identity['name'], '-c',
                         'user.email=' + identity['email'], 'commit-tree', tree,
                         '-p', old_commit or base, input=message)
        # Check the exact patch against an index initialized at the pinned base.
        patch = subprocess.check_output(['git', '-C', str(simulator), 'format-patch',
                                         '--stdout', '--binary', '--full-index',
                                         '--base=' + base, base + '..' + commit])
        combined = subprocess.check_output(['git', '-C', str(simulator), 'diff',
                                            '--binary', '--full-index', base, commit])
        git('read-tree', base, env=env)
        subprocess.run(['git', '-C', str(simulator), 'apply', '--cached', '--check', '-'],
                       input=combined, env=env, check=True)
        if changed:
            git('update-ref', ref, commit, old_commit or '')
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(patch)
    return dict(base=base, branch=branch, commit=commit, files=files,
                patch=str(output), patch_sha256=digest(output))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--work', type=Path, default=BUILD)
    parser.add_argument('--branch', default='p6/qemu-liard-fa4b36d1')
    parser.add_argument('--update-branch', action='store_true',
                        help='Append an incremental commit if the integration branch differs')
    parser.add_argument('--output', type=Path,
                        default=HERE / 'patches/0001-p6-liard.patch')
    args = parser.parse_args()
    print(json.dumps(export(args.work, args.output.resolve(), args.branch,
                            args.update_branch), indent=2))


if __name__ == '__main__':
    main()
