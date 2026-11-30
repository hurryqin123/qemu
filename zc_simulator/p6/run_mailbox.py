#!/usr/bin/env python3
"""Real per-die mailbox/ECLIC, all directed die notifications and CP handoff."""
import argparse
import json
from pathlib import Path
import subprocess
import tempfile
import time

from run_memory import QTest, REPO, HERE
from run_global_p2p import digest
from config import load
from memory_export import MemoryExport

CONTROL, RECORD = 0x20010000, 0x300000
from model_paths import BUILD


def compile_probe(work, cc, dies):
    elf = work / 'mailbox.elf'
    command = [str(cc), '-O2', '-g', '-march=rv64imac_zicsr', '-mabi=lp64',
               '-mcmodel=medany', '-msmall-data-limit=0', '-ffreestanding',
               '-fno-builtin', '-fno-stack-protector', '-nostdlib', '-nostartfiles',
               '-Wl,--no-relax', '-Wl,--build-id=none',
               '-Wl,-T,' + str(HERE / 'runtime/link.ld'), f'-DDIE_COUNT={dies}',
               '-o', str(elf), str(HERE / 'runtime/mailbox.S'),
               str(HERE / 'runtime/mailbox.c'), str(HERE / 'runtime/dma_cp.S')]
    (work / 'compile-command.json').write_text(json.dumps(command, indent=2) + '\n')
    p = subprocess.run(command, capture_output=True, text=True)
    (work / 'compile.log').write_text(p.stdout + p.stderr)
    p.check_returncode()
    return elf


def case(work, args, dies):
    cfg = load(HERE / f'profiles/{dies}die-dual-ep.json')
    elf = compile_probe(work, args.cc, dies)
    result = dict(passed=False, checks={}, die_count=dies, elf_sha256=digest(elf))
    qemu = model = None

    def check(name, value):
        result['checks'][name] = bool(value)
        if not value:
            raise AssertionError(name)

    def read(ep, addr):
        qemu.window(ep, addr)
        return qemu.rd(qemu.windows[ep])

    try:
        with tempfile.TemporaryDirectory(prefix='p6-mailbox-') as temp:
            with MemoryExport(Path(temp) / 'memory.sock') as memory:
                qemu = QTest(work, args.qemu, cfg, memory_export=memory.path)
                memory.receive(cfg)
                command = [str(args.spike), '--runtime-func', '--p6-dispatch-v2',
                           '--cfg-file=' + str(args.system_config),
                           *cfg.spike_topology_args(), *memory.spike_args(), str(elf)]
                (work / 'spike-command.json').write_text(json.dumps(command, indent=2) + '\n')
                with (work / 'spike.log').open('w') as log:
                    model = subprocess.Popen(command, cwd=work, stdout=log, stderr=subprocess.STDOUT,
                                             pass_fds=memory.fds, stdin=subprocess.DEVNULL)
                    end = time.monotonic() + args.timeout
                    while read(0, CONTROL + 12) != 1:
                        error, stage = read(0, CONTROL + 4), read(0, CONTROL + 16)
                        if error or model.poll() is not None or time.monotonic() > end:
                            raise RuntimeError(f'mailbox probe: stage={stage}, error={error:#x}, '
                                               f'model_exit={model.poll()}')
                        time.sleep(.02)
                    check('spike_clean_exit', model.wait(timeout=10) == 0)
                result['firmware_checks'] = read(0, CONTROL + 0x20)
                check('bad_addresses_width_reserved_faults', read(0, CONTROL + 0x44) == 12)
                check('all_directed_die_pairs', read(0, CONTROL + 0x24) == dies * (dies - 1))
                check('all_real_CP_then_IRQ_ack_pairs', read(0, CONTROL + 0x28) == dies * (dies - 1))
                result['records'] = []
                for ep in (0, 1):
                    check(f'ep{ep}_firmware_completed', read(ep, CONTROL + 12) == 1)
                    for die, region in enumerate(cfg.regions()[1:]):
                        for bank in range(6):
                            base = region['base'] + RECORD + bank * 0x100
                            values = [read(ep, base + delta) for delta in range(0, 128, 4)]
                            # Startup 8 channels + stop + forward/ack as both source and target.
                            expected = 9 + (dies - 1) * (6 if bank == 2 else 3)
                            expected_hart = die * 32 + (bank + 1 if bank < 2 else bank + 14)
                            check(f'ep{ep}_die{die}_bank{bank}_real_IRQ_identity_count',
                                  values[0] == 1 and values[1] == expected and
                                  values[2] == expected_hart and values[3] == 0 and
                                  values[6] == 1 and values[7] == 1)
                            check(f'ep{ep}_die{die}_bank{bank}_all_channels_and_local_state',
                                  values[8:16] == [1 + (dies - 1) * (2 if bank == 2 else 1)] * 3 +
                                  [1] * 4 + [2])
                            if ep == 0:
                                result['records'].append(dict(die=die, bank=bank, hart=values[2],
                                                              interrupts=values[1], channels=values[8:16]))
                result['passed'] = True
    finally:
        if model and model.poll() is None:
            model.terminate()
            try:
                model.wait(timeout=5)
            except subprocess.TimeoutExpired:
                model.kill()
                model.wait(timeout=5)
        if qemu:
            qemu.close()
        (work / 'results.json').write_text(json.dumps(result, indent=2) + '\n')
    return result


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--spike', type=Path, default=BUILD / 'objects/spike')
    ap.add_argument('--system-config', type=Path, default=BUILD / 'source/riscv-isa-sim/smart/sm_system.cfg')
    ap.add_argument('--qemu', type=Path, default=REPO / 'build/qemu-system-x86_64')
    ap.add_argument('--cc', type=Path, default=Path('/data/nuclei/gcc/bin/riscv64-unknown-elf-gcc'))
    ap.add_argument('--timeout', type=float, default=120)
    args = ap.parse_args()
    args.spike = args.spike.resolve()
    args.system_config = args.system_config.resolve()
    work = HERE / 'evidence' / f'mailbox-{time.time_ns()}'
    work.mkdir()
    result = dict(passed=False, cases={}, spike_sha256=digest(args.spike), qemu_sha256=digest(args.qemu),
                  source_sha256={name: digest(HERE / name) for name in
                                 ('runtime/mailbox.c', 'runtime/mailbox.S', 'run_mailbox.py',
                                  'apply_mailbox_adapter.py', 'spike_mailbox_mmio.h')})
    try:
        for dies in (4, 8):
            folder = work / f'{dies}die'
            folder.mkdir()
            result['cases'][f'{dies}die'] = case(folder, args, dies)
            print(dies, 'die mailbox/IRQ/CP PASS', flush=True)
        result['passed'] = True
    finally:
        (work / 'results.json').write_text(json.dumps(result, indent=2) + '\n')
        print('Evidence:', work, flush=True)


if __name__ == '__main__':
    main()
