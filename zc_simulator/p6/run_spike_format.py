#!/usr/bin/env python3
"""Check the final Spike snapshot and simulator integration branch formatting."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import time

from format_spike import format_files
from model_paths import BUILD, HERE


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--work', type=Path, default=BUILD)
    parser.add_argument('--branch', default='p6/qemu-liard-fa4b36d1')
    args = parser.parse_args()
    work = args.work.resolve()
    meta = json.loads((work / 'source.json').read_text())
    repo = meta['simulator']['source']
    installed = json.loads((work / 'p6-hardware-adapter.json').read_text())
    result = dict(passed=False, checks={}, branch=args.branch)
    output = HERE / 'evidence' / f'spike-format-{time.time_ns()}.json'

    def check(name, ok):
        result['checks'][name] = bool(ok)
        if not ok:
            raise AssertionError(name)

    def git(*args):
        return subprocess.check_output(['git', '-C', repo, *args])

    try:
        config = git('show', meta['simulator']['commit'] + ':.clang-format')
        check('policy_matches_pinned_simulator', hashlib.sha256(config).hexdigest()
              == installed['clang_format_config_sha256'])
        files = {name: (work / 'source/riscv-isa-sim' / name).read_text()
                 for name in installed['installed_sha256']}
        formatted, version = format_files(files, config)
        result['clang_format_version'] = version
        result['config_sha256'] = hashlib.sha256(config).hexdigest()
        check('formatter_version_matches_build', version == installed['clang_format_version'])
        result['commit'] = git('rev-parse', args.branch).decode().strip()
        for name, value in files.items():
            check(name + '_snapshot_format', value == formatted[name])
            check(name + '_snapshot_hash', hashlib.sha256(value.encode()).hexdigest()
                  == installed['installed_sha256'][name])
            check(name + '_branch_matches_verified_snapshot', git(
                'show', args.branch + ':riscv-isa-sim/' + name) == value.encode())
        changed = git('diff', '--name-only', meta['simulator']['commit'], args.branch).decode().splitlines()
        check('branch_changes_only_adapter_files', set(changed) == {
            'riscv-isa-sim/' + name for name in files})
        result['passed'] = True
    finally:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(result, indent=2) + '\n')
        print('Evidence:', output)
    print(len(result['checks']), 'Spike format/branch checks PASS')


if __name__ == '__main__':
    main()
