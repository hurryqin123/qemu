#!/usr/bin/env python3
"""Real 24/48-slot Spike dispatch/completion through QEMU shared DDR and two EPs."""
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

CONTROL, SEED, MATRIX = 0x20010000, 0x200000, 0x240000


def compile_probe(work, cc, dies):
    elf = work / 'dispatch-v2.elf'
    command = [str(cc), '-O2', '-g', '-march=rv64imac_zicsr', '-mabi=lp64',
               '-mcmodel=medany', '-msmall-data-limit=0', '-ffreestanding',
               '-fno-builtin', '-fno-stack-protector', '-nostdlib', '-nostartfiles',
               '-Wl,--no-relax', '-Wl,--build-id=none',
               '-Wl,-T,' + str(HERE / 'runtime/link.ld'), f'-DDIE_COUNT={dies}',
               '-o', str(elf), str(HERE / 'runtime/dispatch_v2.S'),
               str(HERE / 'runtime/dispatch_v2.c')]
    (work / 'compile-command.json').write_text(json.dumps(command, indent=2) + '\n')
    proc = subprocess.run(command, capture_output=True, text=True)
    (work / 'compile.log').write_text(proc.stdout + proc.stderr)
    proc.check_returncode()
    return elf


def case(work, args, dies):
    config = load(HERE / f'profiles/{dies}die-dual-ep.json')
    total = dies * 6
    elf = compile_probe(work, args.cc, dies)
    result = dict(passed=False, checks={}, die_count=dies, worker_harts=total,
                  elf_sha256=digest(elf), host_task_queue_tested=False,
                  mailbox_irq_tested=False, npu_operator_tested=False)
    qemu = model = None

    def check(name, ok):
        result['checks'][name] = bool(ok)
        if not ok:
            raise AssertionError(name)

    def read(ep, addr):
        qemu.window(ep, addr)
        return qemu.rd(qemu.windows[ep])

    def read64(ep, addr):
        return read(ep, addr) | (read(ep, addr + 4) << 32)

    def write(ep, addr, value):
        qemu.window(ep, addr)
        qemu.wr(qemu.windows[ep], value)

    def wait_for(name, predicate):
        end = time.monotonic() + args.timeout
        while not predicate():
            error = read(0, CONTROL + 4)
            if error:
                raise RuntimeError(f'{name}: firmware error={error:#x}')
            if model.poll() is not None:
                raise RuntimeError(f'{name}: Spike exited {model.returncode}')
            if time.monotonic() >= end:
                raise TimeoutError(name)
            time.sleep(.005)

    try:
        with tempfile.TemporaryDirectory(prefix='zc-p6-dispatch-') as tmp:
            with MemoryExport(Path(tmp) / 'memory.sock') as memory:
                qemu = QTest(work, args.qemu, config, memory_export=memory.path)
                memory.receive(config)
                cmd = [str(args.spike), '--runtime-func', '--p6-dispatch-v2',
                       '--cfg-file=' + str(args.system_config),
                       *config.spike_topology_args(), *memory.spike_args(), str(elf)]
                (work / 'spike-command.json').write_text(json.dumps(cmd, indent=2) + '\n')
                with (work / 'spike.log').open('w') as log:
                    model = subprocess.Popen(cmd, cwd=work, stdout=log,
                                             stderr=subprocess.STDOUT,
                                             pass_fds=memory.fds, stdin=subprocess.DEVNULL)
                    wait_for('firmware ABI checks and boot',
                             lambda: read(0, CONTROL + 8) == 0x50365032)
                    check('firmware_abi_initial_errors_and_atomic_reject_passed',
                          read(1, CONTROL + 8) == 0x50365032)
                    for round_no in (1, 2, 3):
                        slots = list(range(total)) if round_no < 3 else sorted(
                            {0, total - 1} | ({31, 32} if total > 32 else set()))
                        mask = sum(1 << slot for slot in slots)
                        for die, region in enumerate(config.regions()[1:]):
                            ep = (die + round_no) % 2
                            seed = 0x52000000 | (round_no << 8) | die
                            host = 0x13000000 + die * 0x100
                            qemu.wr(host, seed)
                            qemu.submit(ep, region['base'] + SEED, host, 4, 1)
                            qemu.step(1)
                            check(f'r{round_no}_die{die}_seed_dma',
                                  qemu.rd(qemu.regs[ep] + 0x11c) == 2 and
                                  read(1 - ep, region['base'] + SEED) == seed)
                        write(round_no % 2, CONTROL, round_no)
                        wait_for(f'round {round_no} busy checks',
                                 lambda: read(0, CONTROL + 16) == round_no * 10 + 2)
                        check(f'r{round_no}_busy_64bit_mask', read64(1, CONTROL + 32) == mask)
                        write(1 - round_no % 2, CONTROL + 24, round_no)
                        wait_for(f'round {round_no} actual completion',
                                 lambda: read(1, CONTROL + 16) == round_no * 10 + 3)
                        check(f'r{round_no}_done_64bit_mask', read64(0, CONTROL + 40) == mask)
                        check(f'r{round_no}_firmware_errors_zero', read(0, CONTROL + 4) == 0)
                        for ep in (0, 1):
                            for slot in range(total):
                                addr = CONTROL + 0x100 + slot * 8
                                expected_exit = 0x6000 | round_no if slot == total - 1 else 0
                                generation = round_no if round_no < 3 or slot in slots else 2
                                check(f'r{round_no}_ep{ep}_slot{slot}_exit',
                                      read(ep, addr) == expected_exit)
                                check(f'r{round_no}_ep{ep}_slot{slot}_generation',
                                      read(ep, addr + 4) == generation)
                            for target, region in enumerate(config.regions()[1:]):
                                address = region['base'] + MATRIX + round_no * 0x1000
                                qemu.window(ep, address)
                                expected_words = [
                                    0xd6000000 | (round_no << 16) | (slot << 8) | target
                                    if slot in slots else 0 for slot in range(total)]
                                for slot, value in enumerate(expected_words):
                                    check(f'r{round_no}_ep{ep}_target{target}_slot{slot}_global',
                                          qemu.rd(qemu.windows[ep] + slot * 4) == value)
                                host = 0x14000000 + target * 0x1000 + ep * 0x100
                                qemu.submit(ep, address, host, total * 4, 2)
                                qemu.step(1)
                                check(f'r{round_no}_ep{ep}_target{target}_result_dma',
                                      qemu.rd(qemu.regs[ep] + 0x11c) == 2 and
                                      qemu.read(host, total * 4) == b''.join(
                                          w.to_bytes(4, 'little') for w in expected_words))
                        if round_no == 1:
                            qemu.flr(0)
                            for off, value in [(0x10, qemu.regs[0]), (0x14, 0),
                                               (0x18, qemu.windows[0]), (0x1c, 0), (4, 6)]:
                                qemu.cfgwrite(0, off, value)
                            check('ep_flr_preserves_dispatch_model', model.poll() is None)
                    check('spike_clean_exit', model.wait(timeout=args.timeout) == 0)
                    check('final_status_visible_both_eps',
                          read(0, CONTROL + 12) == 1 and read(1, CONTROL + 12) == 1)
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
    ap.add_argument('--cc', type=Path, default=Path('/data/nuclei/gcc/bin/riscv64-unknown-elf-gcc'))
    ap.add_argument('--timeout', type=float, default=30)
    args = ap.parse_args()
    for field in ('spike', 'system_config', 'qemu', 'cc'):
        setattr(args, field, getattr(args, field).resolve())
    work = HERE / 'evidence' / f'dispatch-{time.time_ns()}'
    work.mkdir(parents=True)
    sources = [Path(__file__), HERE / 'apply_dispatch_adapter.py', HERE / 'spike_dispatch_v2.inc',
               HERE / 'p6_dispatch_abi.h', HERE / 'runtime/dispatch_v2.c',
               HERE / 'runtime/dispatch_v2.S', HERE / 'runtime/link.ld']
    result = dict(passed=False, scope='real-firmware-dispatch-v2', cases={},
                  spike_sha256=digest(args.spike), qemu_sha256=digest(args.qemu),
                  sources={str(p.relative_to(HERE)): digest(p) for p in sources})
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
