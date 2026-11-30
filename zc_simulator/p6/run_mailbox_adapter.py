#!/usr/bin/env python3
"""Verify mailbox install provenance, edit protection and non-v2 real IRQ."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
import time

from apply_spike_adapter import apply as shared
from apply_dispatch_adapter import apply as dispatch
from apply_pcie_adapter import apply as pcie
from apply_mailbox_adapter import apply as mailbox
from run_global_p2p import digest
from run_memory import HERE
from config import load
from model_paths import BUILD


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--work', type=Path, default=BUILD)
    ap.add_argument('--baseline-work', type=Path, default=HERE / 'build/reproducible')
    ap.add_argument('--cc', type=Path, default=Path('/data/nuclei/gcc/bin/riscv64-unknown-elf-gcc'))
    args = ap.parse_args()
    build = args.work.resolve()
    folder = HERE / 'evidence' / f'mailbox-adapter-{time.time_ns()}'
    folder.mkdir()
    result = dict(passed=False, checks={}, spike_sha256=digest(build / 'objects/spike'))

    def check(name, value):
        result['checks'][name] = bool(value)
        if not value:
            raise AssertionError(name)

    try:
        for with_pcie in (False, True):
            with tempfile.TemporaryDirectory(prefix='mailbox-install-', dir=build.parent) as temp:
                scratch = Path(temp)
                (scratch / 'source.json').write_bytes((build / 'source.json').read_bytes())
                for name in ('simulator.tar', 'smart_model.tar'):
                    os.link(build / name, scratch / name)
                dest = scratch / 'source/riscv-isa-sim'
                files = ('smart/sm_dispatch.h', 'smart/sm_dispatch.cc', 'riscv/mmu.cc',
                         'spike_main/spike.cc', 'riscv/devices.h', 'riscv/mbox.cc')
                with tarfile.open(scratch / 'simulator.tar') as archive:
                    for name in files:
                        path = dest / name
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_bytes(archive.extractfile('riscv-isa-sim/' + name).read())
                shared(scratch)
                dispatch(scratch)
                if with_pcie:
                    pcie(scratch)
                prefix = 'pcie_' if with_pcie else 'dispatch_'
                before = {name: digest(dest / name) for name in files}
                bad = dest / 'riscv/mbox.cc'
                initial = bad.read_bytes()
                bad.write_bytes(initial + b'\n// local edit\n')
                try:
                    mailbox(scratch)
                except ValueError:
                    check(prefix + 'initial_edits_rejected_before_MMU_write',
                          digest(dest / 'riscv/mmu.cc') == before['riscv/mmu.cc'] and
                          not (scratch / 'p6-mailbox-adapter.json').exists())
                else:
                    raise AssertionError('initial mailbox edits overwritten')
                bad.write_bytes(initial)
                mailbox(scratch)
                record = json.loads((scratch / 'p6-mailbox-adapter.json').read_text())
                def installed_input(name):
                    if name == 'riscv/mmu.cc' and (build / 'p6-legacy-completion-adapter.json').exists():
                        return build / 'p6-legacy-completion-mmu-baseline.cc'
                    hardware = build / ('p6-hardware-baseline-' + name.replace('/', '_'))
                    if (build / 'p6-hardware-adapter.json').exists() and hardware.exists():
                        return hardware
                    return build / 'source/riscv-isa-sim' / name
                check(prefix + 'fresh_install_matches_actual_build', all(
                    digest(installed_input(name)) == value
                    for name, value in record['installed_sha256'].items()))
                mailbox(scratch)
                check(prefix + 'reapply_is_reproducible', json.loads(
                    (scratch / 'p6-mailbox-adapter.json').read_text()) == record)
                for name in record['installed_sha256']:
                    path = dest / name
                    saved = path.read_bytes()
                    path.write_bytes(saved + b'\n// local edit\n')
                    before = {key: digest(dest / key) for key in record['installed_sha256']}
                    try:
                        mailbox(scratch)
                    except ValueError:
                        check(prefix + 'reapply_edits_preserved_' + name, all(
                            digest(dest / key) == value for key, value in before.items()))
                    else:
                        raise AssertionError('reapply overwrote edits')
                    path.write_bytes(saved)
                before = {name: digest(dest / name) for name in record['installed_sha256']}
                for installer in (dispatch, pcie) if with_pcie else (dispatch,):
                    try:
                        installer(scratch)
                    except ValueError:
                        check(prefix + 'earlier_adapter_cannot_overwrite_layer_' + installer.__module__, all(
                            digest(dest / key) == value for key, value in before.items()))
                    else:
                        raise AssertionError('earlier layer overwrote mailbox')
        # Strict no-v2 regression: real bank2/channel7 -> IRQ19 on die0 NPU0.
        elf = folder / 'legacy-mailbox.elf'
        command = [str(args.cc), '-march=rv64imac_zicsr', '-mabi=lp64', '-nostdlib', '-nostartfiles',
                   '-Wl,--no-relax', '-Wl,--build-id=none', '-Wl,-T,' + str(HERE / 'runtime/link.ld'),
                   '-o', str(elf), str(HERE / 'runtime/legacy_mailbox.S')]
        subprocess.run(command, check=True, capture_output=True)
        result['legacy_elf_sha256'] = digest(elf)
        for name, target in (('baseline', args.baseline_work.resolve()), ('p6_no_flag', build)):
            command = [str(target / 'objects/spike'), '--runtime-func', '--cfg-file=' + str(
                target / 'source/riscv-isa-sim/smart/sm_system.cfg'),
                *load(HERE / 'profiles/4die-dual-ep.json').spike_topology_args(), str(elf)]
            (folder / f'{name}-command.json').write_text(json.dumps(command, indent=2) + '\n')
            p = subprocess.run(command, capture_output=True, timeout=30, cwd=folder)
            (folder / f'{name}.log').write_bytes(p.stdout + p.stderr)
            result[f'{name}_spike_sha256'] = digest(target / 'objects/spike')
            check(f'legacy_actual_mailbox_IRQ_{name}', p.returncode == 0)
        result['passed'] = True
        print(len(result['checks']), 'mailbox installer/legacy IRQ checks PASS', flush=True)
    finally:
        (folder / 'results.json').write_text(json.dumps(result, indent=2) + '\n')
        print('Evidence:', folder, flush=True)


if __name__ == '__main__':
    main()
