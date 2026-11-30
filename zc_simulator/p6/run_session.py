#!/usr/bin/env python3
"""Real four/eight-die Spike lifecycle, EP isolation and fresh-epoch checks."""
import argparse
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time

from run_global_p2p import compile_probe, digest, CONTROL, SEED, MATRIX, STATUS
from run_memory import QTest, HERE, REPO
from config import load


def exercise(work, args, dies):
    cfg = load(HERE / f'profiles/{dies}die-dual-ep.json')
    elf = compile_probe(work, args.cc, dies)
    result = dict(passed=False, scope='DDR-probe-model-lifecycle', checks={},
                  worker_harts=dies * 6, elf_sha256=digest(elf),
                  task_completion_abi_tested=False, npu_operators_tested=False)
    qemu = service = None
    stale_fd = None
    service_work = work / 'service'

    def check(name, condition):
        result['checks'][name] = bool(condition)
        if not condition:
            raise AssertionError(name)

    def wait_for(name, predicate, timeout=10):
        end = time.monotonic() + timeout
        while not predicate():
            if service and service.poll() is not None:
                raise RuntimeError(f'service exited: {service.returncode}')
            if time.monotonic() >= end:
                raise TimeoutError(name)
            time.sleep(.01)

    def events():
        path = service_work / 'events.jsonl'
        return [json.loads(line) for line in path.read_text().splitlines() if line]

    def pid(epoch):
        wait_for('model spawn', lambda: any(e['event'] == 'spawn' and e['epoch'] == epoch
                                            for e in events()))
        return next(e['pid'] for e in events() if e['event'] == 'spawn' and e['epoch'] == epoch)

    def session(state):
        return all(qemu.rd(b + 0x24) == state for b in qemu.regs)

    def read(ep, addr):
        qemu.window(ep, addr)
        return qemu.rd(qemu.windows[ep])

    def write(ep, addr, value):
        qemu.window(ep, addr)
        qemu.wr(qemu.windows[ep], value)

    def restore(ep):
        for off, value in [(0x10, qemu.regs[ep]), (0x14, 0),
                           (0x18, qemu.windows[ep]), (0x1c, 0), (4, 6)]:
            qemu.cfgwrite(ep, off, value)

    def running(epoch):
        wait_for(f'epoch{epoch} running', lambda: session(2))
        check(f'epoch{epoch}_both_ep_identity', all(qemu.rd(b + 0x1c) == epoch
                                                  for b in qemu.regs))
        check(f'epoch{epoch}_lifecycle_ready_separate_from_task_ready',
              all(qemu.rd(b + 8) == 5 for b in qemu.regs))
        return pid(epoch)

    def restart(ep, epoch):
        qemu.wr(qemu.regs[ep] + 0x28, 1)
        new_pid = running(epoch)
        check(f'epoch{epoch}_fresh_results', read(0, cfg.regions()[-1]['base'] + MATRIX) == 0)
        return new_pid

    def run_round(epoch, number):
        for die, region in enumerate(cfg.regions()[1:]):
            ep = die % 2
            host = 0x13000000 + die * 0x100
            qemu.wr(host, 0x51000000 | number << 8 | die)
            qemu.submit(ep, region['base'] + SEED, host, 4, 1)
            qemu.step(1)
            check(f'e{epoch}r{number}_die{die}_seed_dma', qemu.rd(qemu.regs[ep] + 0x11c) == 2)
        write(number % 2, CONTROL, number)
        wait_for('all workers', lambda: all(
            read(0, region['base'] + STATUS + core * 4) >= number * 2 + 1
            for region in cfg.regions()[1:] for core in range(6)))
        check(f'e{epoch}r{number}_workers_validated', read(1, CONTROL + 4) == 0)
        for die, region in enumerate(cfg.regions()[1:]):
            for ep in (0, 1):
                host = 0x14000000 + die * 0x1000 + ep * 0x100
                size = dies * 6 * 4
                qemu.submit(ep, region['base'] + MATRIX, host, size, 2)
                qemu.step(1)
                expected = b''.join((0xa6000000 | number << 16 | source << 8 | die)
                                    .to_bytes(4, 'little') for source in range(dies * 6))
                check(f'e{epoch}r{number}_die{die}_ep{ep}_results_dma',
                      qemu.rd(qemu.regs[ep] + 0x11c) == 2 and qemu.read(host, size) == expected)

    def in_flight():
        for ep in (0, 1):
            qemu.submit(ep, cfg.regions()[-1]['base'] + 0x800000 + ep * 0x10000,
                        0x12000000 + ep * 0x10000, 16384, 1, request=77)
        qemu.step(1)
        check(f'epoch{qemu.rd(qemu.regs[0] + 0x1c)}_both_dma_partial', all(
            qemu.rd(b + 0x11c) == 1 and qemu.rd(b + 0x120) == 4096 for b in qemu.regs))

    def failed(tag):
        wait_for(tag, lambda: session(4))
        check(tag + '_both_unavailable', all(qemu.rd(b + 8) == 0 for b in qemu.regs))
        check(tag + '_dma_cancelled_with_progress', all(qemu.rd(b + 0x11c) == 3 and
              qemu.rd(b + 0x120) == 4096 for b in qemu.regs))
        check(tag + '_bar_rejected', read(0, cfg.regions()[-1]['base'] + MATRIX) == 0xffffffff)

    try:
        with tempfile.TemporaryDirectory(prefix='zc-p6-session-') as tmp:
            path = Path(tmp) / 'session.sock'
            command = [sys.executable, str(REPO / 'zc_simulator/tools/p6/session_service.py'),
                       '--profile', str(HERE / f'profiles/{dies}die-dual-ep.json'),
                       '--socket', str(path), '--work', str(service_work),
                       '--spike', str(args.spike), '--system-config', str(args.system_config),
                       '--firmware', str(elf)]
            (work / 'service-command.json').write_text(json.dumps(command, indent=2) + '\n')
            with (work / 'service.log').open('w') as log:
                service = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT)
            wait_for('service socket', path.exists)
            qemu = QTest(work, args.qemu, cfg, session_socket=path,
                         session_timeout_ms=1000, qmp=True)
            first_pid = running(1)
            run_round(1, 1)
            sibling_epoch = qemu.rd(qemu.regs[1] + 0x20)
            qemu.flr(0)
            restore(0)
            check('flr_preserves_card_model_and_sibling', session(2) and
                  pid(1) == first_pid and qemu.rd(qemu.regs[1] + 0x20) == sibling_epoch and
                  qemu.rd(qemu.regs[1] + 0x1c) == 1)
            # Hold a descriptor to old DDR across recovery and attempt a stale write.
            for entry in Path(f'/proc/{qemu.proc.pid}/fd').iterdir():
                try:
                    if os.readlink(entry).startswith(f'/memfd:zc-p6-card0-epoch1-ddr{dies} '):
                        stale_fd = os.open(entry, os.O_RDWR | os.O_CLOEXEC)
                        break
                except FileNotFoundError:
                    continue
            check('old_epoch_fd_retained_for_stale_write_test', stale_fd is not None)
            in_flight()
            os.kill(first_pid, signal.SIGKILL)
            failed('model_killed')
            new_pid = restart(1, 2)
            check('restart_new_model_pid', new_pid != first_pid)
            os.pwrite(stale_fd, (0xdeadbeef).to_bytes(4, 'little'), MATRIX)
            check('old_epoch_write_cannot_corrupt_new_ddr',
                  read(1, cfg.regions()[-1]['base'] + MATRIX) == 0)
            run_round(2, 1)
            run_round(2, 2)
            wait_for('clean exit', lambda: session(3))
            check('normal_exit_retains_results', read(0, CONTROL + 12) == 1 and
                  all(qemu.rd(b + 8) == 1 and qemu.rd(b + 0x30) == 0 for b in qemu.regs))
            restart(0, 3)
            in_flight()
            os.kill(service.pid, signal.SIGSTOP)
            try:
                failed('heartbeat_timeout')
                check('timeout_reason', all(qemu.rd(b + 0x2c) == 4 for b in qemu.regs))
            finally:
                os.kill(service.pid, signal.SIGCONT)
            restart(1, 4)
            run_round(4, 1)
            # Actual QMP whole-machine reset must restart the card, unlike EP FLR.
            qemu.system_reset()
            wait_for('reset epoch increment', lambda: qemu.cfgread(0, 0x10) != qemu.regs[0])
            for ep in (0, 1):
                restore(ep)
            running(5)
            run_round(5, 1)
            run_round(5, 2)
            wait_for('final clean exit', lambda: session(3))
            # Every old child must be reaped before the next spawn.
            wait_for('last child reaped', lambda: any(e['event'] == 'reaped' and
                                                       e['epoch'] == 5 for e in events()))
            live = set()
            ordered = True
            for event in events():
                if event['event'] == 'spawn':
                    ordered &= not live
                    live.add(event['pid'])
                elif event['event'] == 'reaped':
                    live.discard(event['pid'])
            check('one_model_per_card_and_all_reaped', ordered and not live)
            # QEMU disconnect while running must terminate the owned Spike.
            final_pid = restart(0, 6)
            service_pid = service.pid
            in_flight()
            os.kill(service_pid, signal.SIGKILL)
            service.wait(timeout=5)
            # This case deliberately kills the service; bypass its liveness guard.
            end = time.monotonic() + 5
            while not session(4) and time.monotonic() < end:
                time.sleep(.01)
            check('service_death_invalidates_both_eps', session(4) and
                  all(qemu.rd(b + 8) == 0 and qemu.rd(b + 0x11c) == 3 for b in qemu.regs))
            end = time.monotonic() + 5
            state_path = Path(f'/proc/{final_pid}/stat')
            def child_dead():
                try:
                    return state_path.read_text().split(') ', 1)[1][0] in 'ZX'
                except FileNotFoundError:
                    return True
            while not child_dead() and time.monotonic() < end:
                time.sleep(.01)
            check('service_sigkill_kills_model_via_parent_death', child_dead())
            # Relaunch the service and recover through the same card endpoint.
            service = None
            path.unlink(missing_ok=True)
            recovery_work = work / 'service-recovery'
            command[command.index('--work') + 1] = str(recovery_work)
            (work / 'service-recovery-command.json').write_text(json.dumps(command, indent=2) + '\n')
            with (work / 'service-recovery.log').open('w') as log:
                service = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT)
            service_work = recovery_work
            wait_for('replacement service socket', path.exists)
            final_pid = restart(1, 7)
            qemu.close()
            qemu = None
            wait_for('disconnect reaps Spike', lambda: any(e['event'] == 'reaped' and
                                                          e['pid'] == final_pid for e in events()))
            check('qemu_disconnect_reaps_model', not Path(f'/proc/{final_pid}').exists())
            result['passed'] = True
    finally:
        if qemu:
            qemu.close()
        if service and service.poll() is None:
            os.kill(service.pid, signal.SIGCONT)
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
    ap.add_argument('--cc', type=Path,
                    default=Path('/data/nuclei/gcc/bin/riscv64-unknown-elf-gcc'))
    args = ap.parse_args()
    for field in ('spike', 'system_config', 'qemu', 'cc'):
        setattr(args, field, getattr(args, field).resolve())
    work = HERE / 'evidence' / f'session-{time.time_ns()}'
    work.mkdir()
    result = dict(passed=False, scope='DDR-probe-model-lifecycle', cases={},
                  qemu_sha256=digest(args.qemu), spike_sha256=digest(args.spike))
    try:
        for dies in (4, 8):
            child = work / f'{dies}die'
            child.mkdir()
            result['cases'][f'{dies}die'] = exercise(child, args, dies)
            print(f'{dies}die: {len(result["cases"][f"{dies}die"]["checks"])} session checks PASS',
                  flush=True)
        result['passed'] = True
    finally:
        (work / 'results.json').write_text(json.dumps(result, indent=2) + '\n')
        print('Evidence:', work, flush=True)


if __name__ == '__main__':
    main()
