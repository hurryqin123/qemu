#!/usr/bin/env python3
"""Verify all adapter layers using a small temporary source subset, no build."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import tarfile
import tempfile
import time

from apply_spike_adapter import apply as shared
from apply_dispatch_adapter import apply as dispatch
from apply_pcie_adapter import apply as pcie
from apply_mailbox_adapter import apply as mailbox
from apply_legacy_completion import apply as legacy
from apply_hardware_adapter import apply as hardware
from run_memory import HERE
from model_paths import BUILD


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--work', type=Path, default=BUILD)
    args = ap.parse_args()
    build = args.work.resolve()
    evidence = HERE / 'evidence' / f'hardware-adapter-{time.time_ns()}'
    evidence.mkdir()
    result = dict(passed=False, checks={})

    def check(name, ok):
        result['checks'][name] = bool(ok)
        if not ok:
            raise AssertionError(name)

    try:
        with tempfile.TemporaryDirectory(prefix='hardware-install-', dir=build.parent) as temp:
            scratch = Path(temp)
            (scratch / 'source.json').write_bytes((build / 'source.json').read_bytes())
            for name in ('simulator.tar', 'smart_model.tar'):
                os.link(build / name, scratch / name)
            source = scratch / 'source/riscv-isa-sim'
            names = ('spike_main/spike.cc', 'smart/sm_dispatch.h', 'smart/sm_dispatch.cc',
                     'riscv/devices.h', 'riscv/mbox.cc', 'riscv/mmu.cc',
                     'riscv/processor.cc', 'riscv/sim.cc')
            with tarfile.open(scratch / 'simulator.tar') as archive:
                for name in names:
                    path = source / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(archive.extractfile('riscv-isa-sim/' + name).read())
            for apply in (shared, dispatch, pcie, mailbox, legacy):
                apply(scratch)
            path = source / 'riscv/sim.cc'
            saved = path.read_bytes()
            path.write_bytes(saved + b'\n// unexpected local edit\n')
            before = {str(p.relative_to(source)): digest(p) for p in source.rglob('*') if p.is_file()}
            try:
                hardware(scratch)
            except ValueError:
                check('initial_edit_rejected_without_mutation', all(
                    digest(source / n) == h for n, h in before.items()) and
                    not (scratch / 'p6-hardware-adapter.json').exists())
            else:
                raise AssertionError('unexpected source edits overwritten')
            path.write_bytes(saved)
            hardware(scratch)
            manifest = scratch / 'p6-hardware-adapter.json'
            installed = json.loads(manifest.read_text())
            actual = json.loads((build / manifest.name).read_text())
            check('fresh_install_matches_built_sources', installed == actual and all(
                digest(build / 'source/riscv-isa-sim' / n) == h
                for n, h in installed['installed_sha256'].items()))
            hardware(scratch)
            check('reapply_reproducible', json.loads(manifest.read_text()) == installed)
            for name in installed['installed_sha256']:
                path = source / name
                saved = path.read_bytes()
                path.write_bytes(saved + b'\n// unexpected local edit\n')
                before = {n: digest(source / n) for n in installed['installed_sha256']}
                try:
                    hardware(scratch)
                except ValueError:
                    check('reapply_preserves_edits_' + name, all(
                        digest(source / n) == h for n, h in before.items()))
                else:
                    raise AssertionError('local edit overwritten: ' + name)
                path.write_bytes(saved)
            for apply in (dispatch, pcie, mailbox, legacy):
                try:
                    apply(scratch)
                except ValueError:
                    check('older_layer_cannot_overwrite_' + apply.__module__, all(
                        digest(source / n) == h for n, h in installed['installed_sha256'].items()))
                else:
                    raise AssertionError('older adapter overwrote hardware layer')
            hardware(scratch)
        result['passed'] = True
    finally:
        (evidence / 'results.json').write_text(json.dumps(result, indent=2) + '\n')
        print('Evidence:', evidence, flush=True)
    print(len(result['checks']), 'adapter provenance/protection checks PASS')


if __name__ == '__main__':
    main()
