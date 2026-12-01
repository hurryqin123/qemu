#!/usr/bin/env python3
"""Check reproducible installation, edit protection and actual CLI topology rejection."""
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
from run_memory import HERE
from config import load


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--work', type=Path, required=True, help='Existing isolated P6 v2 build')
    ap.add_argument('--baseline-work', type=Path, default=HERE / 'build/reproducible',
                    help='Existing clean source build used for legacy completion comparison')
    ap.add_argument('--cc', type=Path, default=Path('/data/nuclei/gcc/bin/riscv64-unknown-elf-gcc'))
    args = ap.parse_args()
    build = args.work.resolve()
    source = build / 'source/riscv-isa-sim'
    evidence = HERE / 'evidence' / f'dispatch-adapter-{time.time_ns()}'
    evidence.mkdir(parents=True)
    result = dict(passed=False, checks={}, spike_sha256=digest(build / 'objects/spike'))
    result['source_sha256'] = {name: digest(HERE / name) for name in
                              ('run_dispatch_adapter.py', 'apply_dispatch_adapter.py',
                               'apply_spike_adapter.py', 'runtime/legacy_dispatch.S')}
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))

    def check(name, condition):
        result['checks'][name] = bool(condition)
        if not condition:
            raise AssertionError(name)

    try:
        with tempfile.TemporaryDirectory(prefix='dispatch-install-', dir=build.parent) as tmp:
            scratch = Path(tmp)
            (scratch / 'source.json').write_bytes((build / 'source.json').read_bytes())
            for name in ('simulator.tar', 'smart_model.tar'):
                os.link(build / name, scratch / name)
            dest = scratch / 'source/riscv-isa-sim'
            files = ('smart/sm_dispatch.h', 'smart/sm_dispatch.cc', 'riscv/mmu.cc',
                     'spike_main/spike.cc')
            with tarfile.open(scratch / 'simulator.tar') as archive:
                for name in files:
                    path = dest / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(archive.extractfile('riscv-isa-sim/' + name).read())
            apply_shared(scratch)
            initial = {name: digest(dest / name) for name in files}
            bad = dest / 'smart/sm_dispatch.cc'
            saved = bad.read_bytes()
            bad.write_bytes(saved + b'\n// local edit\n')
            try:
                apply_dispatch(scratch)
            except ValueError:
                check('initial_local_edit_rejected_before_spike_write',
                      digest(dest / 'spike_main/spike.cc') == initial['spike_main/spike.cc'] and
                      not (scratch / 'p6-dispatch-adapter.json').exists())
            else:
                raise AssertionError('initial local edits overwritten')
            bad.write_bytes(saved)
            apply_dispatch(scratch)
            installed = json.loads((scratch / 'p6-dispatch-adapter.json').read_text())
            def installed_input(name):
                if name == 'spike_main/spike.cc' and (build / 'p6-pcie-adapter.json').exists():
                    return build / 'p6-pcie-spike-baseline.cc'
                if name == 'riscv/mmu.cc' and (build / 'p6-mailbox-adapter.json').exists():
                    return build / 'p6-mailbox-mmu-baseline.cc'
                hardware = build / ('p6-hardware-baseline-' + name.replace('/', '_'))
                if hardware.exists():
                    return hardware
                return source / name
            check('fresh_install_matches_incremental_build', all(
                digest(installed_input(name)) == expected for name, expected in
                installed['installed_sha256'].items()))
            apply_dispatch(scratch)
            check('reapply_is_reproducible', json.loads(
                (scratch / 'p6-dispatch-adapter.json').read_text()) == installed)
            saved = bad.read_bytes()
            bad.write_bytes(saved + b'\n// local edit\n')
            before = {name: digest(dest / name) for name in installed['installed_sha256']}
            try:
                apply_dispatch(scratch)
            except ValueError:
                check('reapply_local_edit_rejected_without_mutation', all(
                    digest(dest / name) == expected for name, expected in before.items()))
            else:
                raise AssertionError('reapply local edits overwritten')
        firmware = HERE.parent / 'simu/current/images/firmware.riscv'
        for dies in (4, 8):
            cfg = load(HERE / f'profiles/{dies}die-dual-ep.json')
            cases = {'valid': ([], True), 'wrong_die_bw': (['--dieid-bw=3'], False),
                     'wrong_hart_bw': (['--hartid-bw=6'], False),
                     'wrong_chip_count': (['--chip-num=3'], False),
                     'wrong_die_count': (['--die-num=3'], False)}
            for name, (extra, valid) in cases.items():
                command = [str(build / 'objects/spike'), '--runtime-func', '--p6-dispatch-v2',
                           '--cfg-file=' + str(source / 'smart/sm_system.cfg'),
                           *cfg.spike_topology_args(), *extra, '--dump-dts', str(firmware)]
                run = subprocess.run(command, capture_output=True, timeout=30, cwd=evidence)
                key = f'{dies}die-{name}'
                (evidence / f'{key}.log').write_bytes(run.stdout + run.stderr)
                (evidence / f'{key}-command.json').write_text(json.dumps(command, indent=2) + '\n')
                check(key, run.returncode == 0 if valid else run.returncode != 0 and
                      b'P6 dispatcher requires P6 runtime topology' in run.stderr)
        for name, omitted in (('runtime_off', '--runtime-func'), ('global_off', '--glb-en')):
            cfg = load(HERE / 'profiles/8die-dual-ep.json')
            command = [str(build / 'objects/spike'), '--runtime-func', '--p6-dispatch-v2',
                       '--cfg-file=' + str(source / 'smart/sm_system.cfg'),
                       *cfg.spike_topology_args(), '--dump-dts', str(firmware)]
            command.remove(omitted)
            run = subprocess.run(command, capture_output=True, timeout=30, cwd=evidence)
            (evidence / f'{name}.log').write_bytes(run.stdout + run.stderr)
            check(name, run.returncode != 0 and
                  b'P6 dispatcher requires P6 runtime topology' in run.stderr)
        elf = evidence / 'legacy-dispatch.elf'
        command = [str(args.cc.resolve()), '-march=rv64imac_zicsr', '-mabi=lp64', '-nostdlib',
                   '-nostartfiles', '-Wl,--no-relax', '-Wl,--build-id=none',
                   '-Wl,-T,' + str(HERE / 'runtime/link.ld'), '-o', str(elf),
                   str(HERE / 'runtime/legacy_dispatch.S')]
        subprocess.run(command, check=True, capture_output=True)
        result['legacy_elf_sha256'] = digest(elf)
        for name, target in [('baseline', args.baseline_work.resolve()), ('p6_no_flag', build)]:
            spike = target / 'objects/spike'
            command = [str(spike), '--runtime-func', '--cfg-file=' + str(
                target / 'source/riscv-isa-sim/smart/sm_system.cfg'),
                *load(HERE / 'profiles/4die-dual-ep.json').spike_topology_args(), str(elf)]
            run = subprocess.run(command, capture_output=True, timeout=30, cwd=evidence)
            (evidence / f'legacy-{name}.log').write_bytes(run.stdout + run.stderr)
            (evidence / f'legacy-{name}-command.json').write_text(json.dumps(command, indent=2) + '\n')
            result[f'legacy_{name}_spike_sha256'] = digest(spike)
            check(f'legacy_24_core_completion_{name}', run.returncode == 0)
        result['passed'] = True
        print(f'{len(result["checks"])} installer/CLI checks PASS', flush=True)
    finally:
        (evidence / 'results.json').write_text(json.dumps(result, indent=2) + '\n')
        print('Evidence:', evidence, flush=True)


if __name__ == '__main__':
    main()
