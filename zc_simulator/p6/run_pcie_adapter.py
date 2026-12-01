#!/usr/bin/env python3
"""Validate proxy installation provenance, edit protection and opt-in errors."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import resource
import subprocess
import tarfile
import tempfile
import time

from apply_spike_adapter import apply as apply_shared
from apply_dispatch_adapter import apply as apply_dispatch
from apply_pcie_adapter import apply as apply_pcie
from run_memory import HERE
from config import load
from model_paths import BUILD


def sha(path): return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--work', type=Path, default=BUILD)
    args = ap.parse_args()
    build = args.work.resolve()
    source = build / 'source/riscv-isa-sim'
    evidence = HERE / 'evidence' / f'pcie-adapter-{time.time_ns()}'
    evidence.mkdir()
    result = dict(passed=False, checks={}, spike_sha256=sha(build / 'objects/spike'))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))

    def check(name, ok):
        result['checks'][name] = bool(ok)
        if not ok: raise AssertionError(name)

    try:
        with tempfile.TemporaryDirectory(prefix='pcie-install-', dir=build.parent) as temp:
            scratch = Path(temp)
            (scratch / 'source.json').write_bytes((build / 'source.json').read_bytes())
            for name in ('simulator.tar', 'smart_model.tar'):
                os.link(build / name, scratch / name)
            dest = scratch / 'source/riscv-isa-sim'
            with tarfile.open(scratch / 'simulator.tar') as archive:
                for name in ('smart/sm_dispatch.h', 'smart/sm_dispatch.cc',
                             'riscv/mmu.cc', 'spike_main/spike.cc'):
                    path = dest / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(archive.extractfile('riscv-isa-sim/' + name).read())
            apply_shared(scratch)
            apply_dispatch(scratch)
            spike = dest / 'spike_main/spike.cc'
            initial = spike.read_bytes()
            spike.write_bytes(initial + b'\n// local edit\n')
            try:
                apply_pcie(scratch)
            except ValueError:
                check('initial_local_edit_preserved', spike.read_bytes() == initial + b'\n// local edit\n')
            else:
                raise AssertionError('overwrote local edits')
            spike.write_bytes(initial)
            apply_pcie(scratch)
            installed = json.loads((scratch / 'p6-pcie-adapter.json').read_text())
            def installed_input(name):
                hardware = build / ('p6-hardware-baseline-' + name.replace('/', '_'))
                return hardware if hardware.exists() else source / name
            check('fresh_install_matches_actual_build', all(
                sha(installed_input(name)) == expected for name, expected in installed['installed_sha256'].items()))
            apply_pcie(scratch)
            check('reapply_is_reproducible', json.loads((scratch / 'p6-pcie-adapter.json').read_text()) == installed)
            header = dest / 'spike_main/spike_pcie_proxy.h'
            original = header.read_bytes()
            header.write_bytes(original + b'\n// local edit\n')
            before = spike.read_bytes()
            try:
                apply_pcie(scratch)
            except ValueError:
                check('reapply_rejects_local_edit_without_mutation',
                      header.read_bytes() == original + b'\n// local edit\n' and spike.read_bytes() == before)
            else:
                raise AssertionError('overwrote proxy local edits')
            header.write_bytes(original)
            bad = dest / 'riscv/mmu.cc'
            bad.write_bytes(bad.read_bytes() + b'\n// local edit\n')
            try:
                apply_pcie(scratch)
            except ValueError:
                check('dispatcher_dependency_edit_rejected', spike.read_bytes() == before)
            else:
                raise AssertionError('ignored changed dispatcher input')
        command = [str(build / 'objects/spike'), '--runtime-func', '--p6-pcie-proxy',
                   '--cfg-file=' + str(source / 'smart/sm_system.cfg'),
                   *load(HERE / 'profiles/4die-dual-ep.json').spike_topology_args()]
        for name, extra in [('missing_shared_and_dispatch', []),
                            ('missing_shared', ['--p6-dispatch-v2'])]:
            run = subprocess.run(command + extra + ['--dump-dts', str(
                HERE.parent / 'simu/current/images/firmware.riscv')],
                capture_output=True, cwd=evidence, timeout=30)
            (evidence / f'{name}.log').write_bytes(run.stdout + run.stderr)
            check(name, run.returncode != 0 and
                  b'P6 PCIe proxy requires shared DDR and dispatcher v2' in run.stderr)
        result['passed'] = True
        print(len(result['checks']), 'proxy installer/CLI checks PASS')
    finally:
        (evidence / 'results.json').write_text(json.dumps(result, indent=2) + '\n')
        print('Evidence:', evidence)


if __name__ == '__main__':
    main()
