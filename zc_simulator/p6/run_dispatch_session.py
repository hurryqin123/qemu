#!/usr/bin/env python3
"""Recover real 24/48-core dispatch probes across model death and card epochs."""
import argparse
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time

from run_dispatch import compile_probe, CONTROL, SEED, MATRIX
from run_global_p2p import digest
from run_memory import QTest, REPO, HERE
from config import load


def case(work, args, dies):
    cfg = load(HERE / f'profiles/{dies}die-dual-ep.json')
    total, mask = dies * 6, (1 << (dies * 6)) - 1
    elf = compile_probe(work, args.cc, dies)
    result = dict(passed=False, checks={}, scope='dispatch-probe-epoch-recovery',
                  die_count=dies, production_task_queue_tested=False)
    qemu = service = None
    stale_fd = None
    service_work = work / 'service'

    def check(name, condition):
        result['checks'][name] = bool(condition)
        if not condition:
            raise AssertionError(name)

    def events():
        return [json.loads(line) for line in
                (service_work / 'events.jsonl').read_text().splitlines() if line]

    def wait_for(name, predicate):
        end = time.monotonic() + 10
        while not predicate():
            if service.poll() is not None:
                raise RuntimeError('supervisor exited')
            if time.monotonic() >= end:
                raise TimeoutError(name)
            time.sleep(.01)

    def session(state):
        return all(qemu.rd(b + 0x24) == state for b in qemu.regs)

    def read(ep, addr):
        qemu.window(ep, addr)
        return qemu.rd(qemu.windows[ep])

    def read64(ep, addr):
        return read(ep, addr) | read(ep, addr + 4) << 32

    def write(ep, addr, value):
        qemu.window(ep, addr)
        qemu.wr(qemu.windows[ep], value)

    def model_pid(epoch):
        wait_for(f'epoch {epoch} ready', lambda: session(2))
        return next(e['pid'] for e in events() if e['event'] == 'spawn' and e['epoch'] == epoch)

    def start_round(epoch, number):
        for die, region in enumerate(cfg.regions()[1:]):
            host, ep = 0x13000000 + die * 0x100, die % 2
            qemu.wr(host, 0x52000000 | number << 8 | die)
            qemu.submit(ep, region['base'] + SEED, host, 4, 1)
            qemu.step(1)
            check(f'e{epoch}r{number}_die{die}_seed', qemu.rd(qemu.regs[ep] + 0x11c) == 2)
        write(number % 2, CONTROL, number)
        wait_for('all selected cores busy', lambda: read(0, CONTROL + 16) == number * 10 + 2)
        expected = mask if number < 3 else sum(1 << s for s in
            ({0, total - 1} | ({31, 32} if total > 32 else set())))
        check(f'e{epoch}r{number}_busy_mask', read64(1, CONTROL + 32) == expected)
        return expected

    def finish_round(epoch, number, expected):
        write(1 - number % 2, CONTROL + 24, number)
        wait_for('selected cores completed', lambda: read(1, CONTROL + 16) == number * 10 + 3)
        check(f'e{epoch}r{number}_completed_mask', read64(0, CONTROL + 40) == expected)
        check(f'e{epoch}r{number}_firmware_validated_abi', read(1, CONTROL + 4) == 0)
        for ep in (0, 1):
            for slot in range(total):
                check(f'e{epoch}r{number}_ep{ep}_slot{slot}_exit',
                      read(ep, CONTROL + 0x100 + slot * 8) ==
                      (0x6000 | number if slot == total - 1 else 0))
            for target, region in enumerate(cfg.regions()[1:]):
                address = region['base'] + MATRIX + number * 0x1000
                host = 0x14000000 + target * 0x1000 + ep * 0x100
                qemu.submit(ep, address, host, total * 4, 2)
                qemu.step(1)
                expected_data = b''.join(
                    ((0xd6000000 | number << 16 | slot << 8 | target)
                     if (expected >> slot) & 1 else 0).to_bytes(4, 'little')
                    for slot in range(total))
                check(f'e{epoch}r{number}_ep{ep}_die{target}_dma',
                      qemu.rd(qemu.regs[ep] + 0x11c) == 2 and
                      qemu.read(host, total * 4) == expected_data)

    def restart(epoch):
        qemu.wr(qemu.regs[1] + 0x28, 1)
        new_pid = model_pid(epoch)
        check(f'e{epoch}_identity', all(qemu.rd(b + 0x1c) == epoch for b in qemu.regs))
        check(f'e{epoch}_fresh_task_state', read(0, CONTROL + 16) == 0 and
              read(1, CONTROL + 0x104) == 0 and
              read(1, cfg.regions()[-1]['base'] + MATRIX + 0x1000) == 0)
        return new_pid

    try:
        with tempfile.TemporaryDirectory(prefix='zc-p6-dispatch-session-') as tmp:
            socket_path = Path(tmp) / 'session.sock'
            command = [sys.executable, str(REPO / 'zc_simulator/tools/p6/session_service.py'),
                       '--profile', str(HERE / f'profiles/{dies}die-dual-ep.json'),
                       '--socket', str(socket_path), '--work', str(service_work),
                       '--spike', str(args.spike), '--system-config', str(args.system_config),
                       '--firmware', str(elf), '--dispatch-v2']
            (work / 'service-command.json').write_text(json.dumps(command, indent=2) + '\n')
            with (work / 'service.log').open('w') as log:
                service = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT)
            wait_for('service listens', socket_path.exists)
            qemu = QTest(work, args.qemu, cfg, session_socket=socket_path,
                         session_timeout_ms=1000)
            first_pid = model_pid(1)
            check('lifecycle_ready_separate_from_task_queue_ready',
                  all(qemu.rd(b + 8) == 5 for b in qemu.regs))
            finish_round(1, 1, start_round(1, 1))
            start_round(1, 2)  # Kill with all 24/48 actual task cores still busy.
            for entry in Path(f'/proc/{qemu.proc.pid}/fd').iterdir():
                try:
                    if os.readlink(entry).startswith(f'/memfd:zc-p6-card0-epoch1-ddr{dies} '):
                        stale_fd = os.open(entry, os.O_RDWR | os.O_CLOEXEC)
                        break
                except FileNotFoundError:
                    continue
            check('old_backing_retained', stale_fd is not None)
            os.kill(first_pid, signal.SIGKILL)
            wait_for('model failure propagated', lambda: session(4))
            check('failed_tasks_unavailable_both_eps', all(qemu.rd(b + 8) == 0 for b in qemu.regs))
            second_pid = restart(2)
            check('new_model_instance', second_pid != first_pid)
            os.pwrite(stale_fd, b'\xde\xad\xbe\xef', MATRIX + 0x1000)
            check('stale_result_cannot_enter_new_epoch',
                  read(0, cfg.regions()[-1]['base'] + MATRIX + 0x1000) == 0)
            for number in (1, 2, 3):
                finish_round(2, number, start_round(2, number))
            wait_for('normal model exit', lambda: session(3))
            check('normal_exit_keeps_last_task_result',
                  read(1, CONTROL + 12) == 1 and
                  read(0, CONTROL + 0x100 + (total - 1) * 8) == 0x6003)
            restart(3)
            finish_round(3, 1, start_round(3, 1))
            qemu.close()
            qemu = None
            wait_for('disconnect reaps active model', lambda: any(
                e['event'] == 'reaped' and e['epoch'] == 3 for e in events()))
            live = set()
            ordered = True
            for event in events():
                if event['event'] == 'spawn':
                    ordered &= not live
                    live.add(event['pid'])
                elif event['event'] == 'reaped':
                    live.discard(event['pid'])
            check('one_model_at_a_time_all_reaped', ordered and not live)
            result['passed'] = True
    finally:
        if qemu:
            qemu.close()
        if service and service.poll() is None:
            service.terminate()
            try:
                service.wait(timeout=5)
            except subprocess.TimeoutExpired:
                service.kill()
                service.wait(timeout=5)
        if stale_fd is not None:
            os.close(stale_fd)
        (work / 'results.json').write_text(json.dumps(result, indent=2) + '\n')
    return result


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--spike', type=Path, required=True)
    ap.add_argument('--system-config', type=Path, required=True)
    ap.add_argument('--qemu', type=Path, default=REPO / 'build/qemu-system-x86_64')
    ap.add_argument('--cc', type=Path, default=Path('/data/nuclei/gcc/bin/riscv64-unknown-elf-gcc'))
    args = ap.parse_args()
    for field in ('spike', 'system_config', 'qemu', 'cc'):
        setattr(args, field, getattr(args, field).resolve())
    work = HERE / 'evidence' / f'dispatch-session-{time.time_ns()}'
    work.mkdir(parents=True)
    result = dict(passed=False, cases={}, spike_sha256=digest(args.spike),
                  qemu_sha256=digest(args.qemu), source_sha256=digest(Path(__file__)))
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
