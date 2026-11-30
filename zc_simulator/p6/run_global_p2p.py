#!/usr/bin/env python3
"""Run real MCU/NPU all-pairs global DDR traffic with QEMU's two EPs."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time

from run_memory import QTest, REPO, HERE
from config import load, DDR1_BASE
from memory_export import MemoryExport

CONTROL = 0x20010000
SEED, MATRIX, STATUS = 0x200000, 0x210000, 0x220000


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def compile_probe(work, cc, dies):
    elf = work / 'global-p2p.elf'
    command = [str(cc), '-O2', '-g', '-march=rv64imac_zicsr', '-mabi=lp64',
               '-mcmodel=medany', '-msmall-data-limit=0', '-ffreestanding',
               '-fno-builtin', '-fno-stack-protector', '-nostdlib', '-nostartfiles',
               '-Wl,--no-relax', '-Wl,--build-id=none',
               '-Wl,-T,' + str(HERE / 'runtime/link.ld'), f'-DDIE_COUNT={dies}',
               '-o', str(elf), str(HERE / 'runtime/global_p2p.S'),
               str(HERE / 'runtime/global_p2p.c')]
    (work / 'compile-command.json').write_text(json.dumps(command, indent=2) + '\n')
    subprocess.run(command, check=True, capture_output=True)
    return elf


def case(work, args, dies):
    config = load(HERE / f'profiles/{dies}die-dual-ep.json')
    elf = compile_probe(work, args.cc, dies)
    result = dict(passed=False, checks={}, die_count=dies,
                  worker_harts=6 * dies, firmware_harts=dies,
                  dispatcher_completion_tested=False, model_lifecycle_tested=False,
                  elf_sha256=digest(elf))
    qemu = model = None

    def check(name, condition):
        result['checks'][name] = bool(condition)
        if not condition:
            raise AssertionError(name)

    def read(ep, addr):
        qemu.window(ep, addr)
        return qemu.rd(qemu.windows[ep])

    def write(ep, addr, value):
        qemu.window(ep, addr)
        qemu.wr(qemu.windows[ep], value)

    def wait_for(name, predicate):
        end = time.monotonic() + args.timeout
        while not predicate():
            if model.poll() is not None:
                raise RuntimeError(f'Spike exited {model.returncode} waiting for {name}')
            if time.monotonic() >= end:
                raise TimeoutError(f'{name}; firmware error={read(0, CONTROL + 4):#x}')
            time.sleep(.01)

    try:
        with tempfile.TemporaryDirectory(prefix='zc-p6-model-') as tmp:
            with MemoryExport(Path(tmp) / 'memory.sock') as memory:
                qemu = QTest(work, args.qemu, config, memory_export=memory.path)
                memory.receive(config)
                check('all_qemu_backings_received', len(memory.fds) == dies + 1)
                cmd = [str(args.spike), '--runtime-func',
                       '--cfg-file=' + str(args.system_config),
                       *config.spike_topology_args(), *memory.spike_args(), str(elf)]
                (work / 'spike-command.json').write_text(json.dumps(cmd, indent=2) + '\n')
                with (work / 'spike.log').open('w') as log:
                    model = subprocess.Popen(cmd, cwd=work, stdout=log,
                                             stderr=subprocess.STDOUT,
                                             pass_fds=memory.fds, stdin=subprocess.DEVNULL)
                    wait_for('firmware boot', lambda: read(0, CONTROL + 8) == 0x50365032)
                    check('firmware_ready_visible_to_both_eps',
                          read(1, CONTROL + 8) == 0x50365032)
                    for round_no in (1, 2):
                        for die in range(dies):
                            addr = config.global_address(die // 4, die % 4, DDR1_BASE)
                            ep = die % 2
                            seed = 0x51000000 | round_no << 8 | die
                            host = 0x13000000 + die * 0x100
                            qemu.wr(host, seed)
                            qemu.submit(ep, addr + SEED, host, 4, 1)
                            qemu.step(1)
                            check(f'r{round_no}_die{die}_host_dma_seed',
                                  qemu.rd(qemu.regs[ep] + 0x11c) == 2 and
                                  read(1 - ep, addr + SEED) == seed)
                        write((round_no - 1) % 2, CONTROL, round_no)
                        wait_for(f'round {round_no} all cores', lambda: all(
                            read(0, r['base'] + STATUS + core * 4) >= round_no * 2 + 1
                            for r in config.regions()[1:] for core in range(6)))
                        check(f'round{round_no}_core_self_checks', read(0, CONTROL + 4) == 0)
                        for target, region in enumerate(config.regions()[1:]):
                            for ep in (0, 1):
                                qemu.window(ep, region['base'] + MATRIX)
                                for source in range(6 * dies):
                                    expected = 0xa6000000 | round_no << 16 | source << 8 | target
                                    check(f'r{round_no}_ep{ep}_source{source}_target{target}',
                                          qemu.rd(qemu.windows[ep] + source * 4) == expected)
                                host = 0x14000000 + target * 0x1000 + ep * 0x100
                                length = 6 * dies * 4
                                qemu.submit(ep, region['base'] + MATRIX, host, length, 2)
                                qemu.step(1)
                                expected = b''.join((0xa6000000 | round_no << 16 |
                                                    source << 8 | target).to_bytes(4, 'little')
                                                   for source in range(6 * dies))
                                check(f'r{round_no}_ep{ep}_die{target}_dma_results',
                                      qemu.rd(qemu.regs[ep] + 0x11c) == 2 and
                                      qemu.read(host, length) == expected)
                        if round_no == 1:
                            qemu.flr(0)
                            # PCI FLR clears BARs/Command; re-enable this EP only.
                            for off, value in [(0x10, qemu.regs[0]), (0x14, 0),
                                               (0x18, qemu.windows[0]), (0x1c, 0), (4, 6)]:
                                qemu.cfgwrite(0, off, value)
                            check('ep0_flr_preserves_backend_and_memory',
                                  model.poll() is None and read(1, CONTROL) == 1)
                    check('spike_exit_zero', model.wait(timeout=args.timeout) == 0)
                    check('firmware_done_visible_to_both_eps',
                          read(0, CONTROL + 12) == 1 and read(1, CONTROL + 12) == 1)
                    # Memory readiness remains distinct from production model readiness.
                    check('model_ready_not_advertised', all(
                        qemu.rd(base + 8) == 1 for base in qemu.regs))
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
    ap.add_argument('--spike', type=Path, required=True)
    ap.add_argument('--system-config', type=Path, required=True)
    ap.add_argument('--qemu', type=Path, default=REPO / 'build/qemu-system-x86_64')
    ap.add_argument('--cc', type=Path,
                    default=Path('/data/nuclei/gcc/bin/riscv64-unknown-elf-gcc'))
    ap.add_argument('--timeout', type=float, default=30)
    args = ap.parse_args()
    for field in ('spike', 'system_config', 'qemu', 'cc'):
        setattr(args, field, getattr(args, field).resolve())
    work = HERE / 'evidence' / f'global-p2p-{time.time_ns()}'
    work.mkdir(parents=True)
    result = dict(passed=False, scope='real-MCU-NPU-global-DDR-only', cases={},
                  qemu_sha256=digest(args.qemu), spike_sha256=digest(args.spike),
                  system_config_sha256=digest(args.system_config),
                  source_sha256={p.name: digest(p) for p in
                                 [Path(__file__), *sorted((HERE / 'runtime').iterdir())]})
    try:
        for dies in (4, 8):
            child = work / f'{dies}die'
            child.mkdir()
            result['cases'][f'{dies}die'] = case(child, args, dies)
            print(f'{dies}die: {len(result["cases"][f"{dies}die"]["checks"])} checks PASS',
                  flush=True)
        result['passed'] = True
    finally:
        (work / 'results.json').write_text(json.dumps(result, indent=2) + '\n')
        print('Evidence:', work, flush=True)


if __name__ == '__main__':
    main()
