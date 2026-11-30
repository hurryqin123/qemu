#!/usr/bin/env python3
"""Audit the local P6 customer changes and preserved legacy artifacts."""
import ast
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tarfile

from customer_launch import HERE, REPO, BUILD, save
from model_paths import SIMULATOR_REVISION


def digest(path):
    h = hashlib.sha256()
    with path.open('rb') as f:
        for data in iter(lambda: f.read(1 << 20), b''):
            h.update(data)
    return h.hexdigest()


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--validation-index', type=Path, default=HERE / 'evidence/main-results.json')
    ap.add_argument('--output', type=Path, default=HERE / 'evidence/customer-static-v17.json')
    args = ap.parse_args()
    report = dict(passed=False, checks={}, files={})
    checks = report['checks']
    try:
        roots = [HERE, REPO / 'zc_simulator/tools/p6', REPO / 'zc_simulator/desktop',
                 REPO / 'zc_simulator/cli']
        for root in roots:
            for path in sorted(root.glob('*.py')):
                ast.parse(path.read_text(), filename=str(path))
                name = str(path.relative_to(REPO))
                checks[name + '_syntax'] = True
                report['files'][name] = digest(path)
        command = ['git', 'diff', '--name-only', 'HEAD', '--'] + [
            f'zc_simulator/p{i}' for i in range(6)]
        checks['no_P0_P5_tracked_source_diff'] = not subprocess.check_output(command,
            cwd=REPO, text=True).strip()
        original = Path('/data/simulator/seal/sim_bak/simulator')
        report['original_simulator_status'] = subprocess.check_output(
            ['git', '-C', str(original), 'status', '--short'], text=True)
        checks['original_simulator_tracked_clean'] = not subprocess.check_output(
            ['git', '-C', str(original), 'diff', 'HEAD', '--name-only'], text=True).strip()
        source_meta = json.loads((BUILD / 'source.json').read_text())
        report['original_simulator_current_commit'] = subprocess.check_output(
            ['git', '-C', str(original), 'rev-parse', 'HEAD'], text=True).strip()
        report['original_simulator_main_commit'] = subprocess.check_output(
            ['git', '-C', str(original), 'rev-parse', 'main'], text=True).strip()
        report['isolated_simulator_pinned_commit'] = source_meta['simulator']['commit']
        checks['isolated_simulator_matches_selected_main_revision'] = \
            source_meta['simulator']['commit'] == SIMULATOR_REVISION
        model_gitlink = subprocess.check_output(['git', '-C', str(original),
            'ls-tree', source_meta['simulator']['commit'], 'riscv-isa-sim/smart_model'],
            text=True).split()[2]
        checks['smart_model_matches_selected_main_gitlink'] = \
            source_meta['smart_model']['commit'] == model_gitlink
        checks['isolated_archive_matches_pinned_build'] = digest(BUILD / 'simulator.tar') == \
            source_meta['simulator']['archive_sha256']
        for name in ('simulator', 'smart_model'):
            pinned = source_meta[name]
            archive = subprocess.check_output(['git', '-C', pinned['source'], 'archive',
                                                '--format=tar', pinned['commit']])
            checks[name + '_archive_matches_git_commit'] = \
                hashlib.sha256(archive).hexdigest() == pinned['archive_sha256']
        sys.path.insert(0, str(REPO / 'zc_simulator/p5'))
        from linux_bundle import validate_bundle
        bundle = (REPO / 'zc_simulator/simu/current').resolve()
        validate_bundle(bundle)
        checks['published_bundle_all_hashes_valid'] = True
        report['published_spike_sha256'] = digest(bundle / 'bin/spike')
        checks['published_spike_unchanged'] = report['published_spike_sha256'] == \
            'be5144c299cd8604880db67f36399114df7f505f5f85521393f830fc567940d3'
        build = json.loads((BUILD / 'build-result.json').read_text())
        checks['isolated_build_manifest_matches_artifacts'] = all(
            digest(BUILD / name) == expected for name, expected in build['files'].items())
        report['isolated_spike_sha256'] = digest(BUILD / 'objects/spike')
        # Last adapter owns layered files; earlier inputs remain documented.
        installed = {}
        for name in ('p6-dispatch-adapter.json', 'p6-pcie-adapter.json',
                     'p6-mailbox-adapter.json', 'p6-legacy-completion-adapter.json',
                     'p6-hardware-adapter.json'):
            installed.update(json.loads((BUILD / name).read_text())['installed_sha256'])
        installed['spike_main/spike_shared_memory.h'] = json.loads(
            (BUILD / 'p6-adapter.json').read_text())['header_sha256']
        checks['all_current_adapter_sources_match'] = all(
            digest(BUILD / 'source/riscv-isa-sim' / name) == expected
            for name, expected in installed.items())
        # Check the complete source snapshot, including untouched model code.
        # Only adapter files may differ; interpreter caches are not sources.
        source = BUILD / 'source'
        baseline = {}
        for name, prefix in (('simulator', Path('.')),
                             ('smart_model', Path('riscv-isa-sim/smart_model'))):
            with tarfile.open(BUILD / (name + '.tar')) as archive:
                for item in archive:
                    if item.isfile() and '__pycache__' not in Path(item.name).parts:
                        baseline[str(prefix / item.name)] = hashlib.sha256(
                            archive.extractfile(item).read()).hexdigest()
        actual = {str(p.relative_to(source)): digest(p) for p in source.rglob('*')
                  if p.is_file() and '__pycache__' not in p.relative_to(source).parts}
        modified = sorted(n for n in baseline if n in actual and actual[n] != baseline[n])
        added = sorted(set(actual) - set(baseline))
        missing = sorted(set(baseline) - set(actual))
        allowed = {'riscv-isa-sim/' + n for n in installed}
        report['isolated_source_delta'] = dict(modified=modified, added=added, missing=missing)
        checks['isolated_source_changes_limited_to_adapters'] = \
            not missing and set(modified + added) == allowed
        report['qemu_sha256'] = digest(REPO / 'build/qemu-system-x86_64')
        validation = json.loads(args.validation_index.read_text())
        checks['validated_qemu_binary_matches'] = report['qemu_sha256'] == validation['qemu_sha256']
        checks['validated_spike_binary_matches'] = report['isolated_spike_sha256'] == validation['spike_sha256']
        for run in validation['runs']:
            path = REPO / run['result']
            key = 'validated_evidence_' + path.parent.name
            checks[key] = digest(path) == run['sha256'] and json.loads(path.read_text())['passed']
        for name, expected in validation['source_sha256'].items():
            checks['validated_source_' + name] = digest(REPO / name) == expected
        checks['tracked_patch_whitespace'] = subprocess.run(
            ['git', 'diff', '--check'], cwd=REPO, capture_output=True).returncode == 0
        for path in (HERE / 'spike_legacy_completion.h', HERE / 'linux/p6_driver.c',
                     HERE / 'customer/monitor.c'):
            report['files'][str(path.relative_to(REPO))] = digest(path)
        report['passed'] = all(checks.values())
        if not report['passed']:
            raise AssertionError([name for name, passed in checks.items() if not passed])
    finally:
        save(args.output, report)
    print(f'{len(checks)} static/preservation checks PASS')


if __name__ == '__main__':
    main()
