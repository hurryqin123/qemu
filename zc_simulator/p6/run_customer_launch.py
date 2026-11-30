#!/usr/bin/env python3
"""Short regression of the actual two-terminal customer CLI, without a demo task."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time

from customer_launch import REPO, HERE, save, stop


def wait_for(predicate, processes, timeout=90):
    end = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= end or any(p.poll() is not None for p in processes):
            raise RuntimeError('customer CLI did not reach expected state; inspect terminal logs')
        time.sleep(.05)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--dies', type=int, choices=(4, 8), default=8)
    ap.add_argument('--cards', type=int, choices=(1, 2, 8), default=1)
    ap.add_argument('--cc', type=Path, default=Path('/data/nuclei/gcc/bin/riscv64-unknown-elf-gcc'))
    ap.add_argument('--access-trace', action='store_true')
    args = ap.parse_args()
    work = HERE / 'evidence' / f'customer-launch-{args.cards}-{args.dies}-{time.time_ns()}'
    work.mkdir()
    result = dict(passed=False, cards=args.cards, dies=args.dies, checks={},
                  p5_device_abi_compatible=False)
    processes = []

    def check(name, value):
        result['checks'][name] = bool(value)
        if not value:
            raise AssertionError(name)

    try:
        command = [str(args.cc), '-nostdlib', '-nostartfiles', '-march=rv64imac_zicsr_zifencei',
                   '-mabi=lp64', '-Wl,-T,' + str(HERE / 'customer/image.ld'),
                   '-Wl,--defsym=IMAGE_BASE=0x4000800000', '-Wl,--build-id=none',
                   '-o', str(work / 'image.elf'), str(HERE / 'customer/cfg_image.S')]
        subprocess.run(command, check=True, capture_output=True)
        subprocess.run([str(args.cc).removesuffix('gcc') + 'objcopy', '-O', 'binary',
                        str(work / 'image.elf'), str(work / 'image.bin')], check=True)
        cfg = work / 'firmware.cfg'
        cfg.write_text('\n'.join(['runtime_func:1', f'pc_num:{args.dies * 6}'] +
            [f'[{die * 32 + core},0x4000800000,./image.bin]'
             for die in range(args.dies) for core in (1, 2, 16, 17, 18, 19)] +
            ['ddr_input_num:0', 'ddr_output_num:0', 'l1buf_input_num:0',
             'l1buf_output_num:0']) + '\n')
        commands = [[sys.executable, str(REPO / 'zc_simulator/cli/spike.py'),
             '--platform', 'p6', '--mode', 'backend', '--cards', str(args.cards),
             '--dies', str(args.dies), '--cfg', str(cfg), '--work', str(work / 'spike')],
            [sys.executable, str(REPO / 'zc_simulator/cli/qemu.py'),
             '--backends', str(work / 'spike/backends.json'), '--guest', 'console',
             '--memory', '512M', '--work', str(work / 'qemu')]]
        if args.access_trace:
            commands[1].insert(2, '--access-trace')
        save(work / 'commands.json', commands)
        with (work / 'terminal-A.log').open('w') as log:
            processes.append(subprocess.Popen(commands[0], stdout=log, stderr=subprocess.STDOUT))
        wait_for(lambda: (work / 'spike/backends.json').exists(), processes, 30)
        with (work / 'terminal-B.log').open('w') as log:
            processes.append(subprocess.Popen(commands[1], stdin=subprocess.PIPE,
                                              stdout=log, stderr=subprocess.STDOUT))
        def text():
            return (work / 'terminal-B.log').read_text(errors='replace')
        wait_for(lambda: 'ZC_CONSOLE_READY' in text(), processes)
        vm = processes[-1]
        # Count actual endpoints and nodes after Linux enumeration. No demo init/ATU.
        vm.stdin.write(b'cat /sys/bus/pci/devices/*/device\nls /dev/p6_c*\necho CUSTOMER_COMMANDS_OK\n')
        vm.stdin.flush()
        wait_for(lambda: '\nCUSTOMER_COMMANDS_OK\n' in text(), processes, 15)
        for card in range(args.cards):
            event = work / f'spike/card{card}/service/events.jsonl'
            wait_for(lambda event=event: '"event": "exit"' in event.read_text(), processes, 30)
            events = [json.loads(line) for line in event.read_text().splitlines()]
            check(f'card{card}_one_actual_model', sum(e['event'] == 'spawn' for e in events) == 1)
            check(f'card{card}_customer_images_complete', any(e['event'] == 'exit' and
                  e['exit_code'] == 0 for e in events))
            spike_log = (work / f'spike/card{card}/service/epoch-1/spike.log').read_text(errors='replace')
            check(f'card{card}_all_worker_completions', spike_log.count('exit, exit_code=0') == args.dies * 6)
        check('Linux_all_EP_enumerated', text().count('0xabce') == args.cards * 2)
        check('guest_driver_nodes', all(f'/dev/p6_c{card}_e{ep}' in text()
              for card in range(args.cards) for ep in (0, 1)))
        check('guest_ready_without_demo', 'P6_LINUX_READY' not in text() and 'ZC_CONSOLE_READY' in text())
        guest = json.loads((work / 'qemu/guest-manifest.json').read_text())
        check('demo_application_not_built_or_embedded', 'module/p6_app' not in guest['files'] and
              not (work / 'qemu/module/p6_app').exists())
        qemu_command = json.loads((work / 'qemu/command.json').read_text())
        check('access_trace_option_forwarded', sum('access-trace=on' in a for a in qemu_command) ==
              (args.cards if args.access_trace else 0))
        trace_present = '"platform":"p6"' in (work / 'qemu/qemu.log').read_text()
        check('access_trace_output_matches_option', trace_present == args.access_trace)
        check('task_queue_off', sum('task-queue=off' in a for a in qemu_command) == args.cards)
        check('firmware_pcie_on', sum('firmware-pcie=on' in a for a in qemu_command) == args.cards)
        check('no_test_ATU_preinstalled', not json.loads((work / 'qemu/console.json').read_text())['address_tables_installed'])
        vm.stdin.write(b'poweroff -f\n')
        vm.stdin.flush()
        check('QEMU_clean_exit', vm.wait(timeout=30) == 0)
        check('terminal_A_keeps_backend_ownership', processes[0].poll() is None)
        check('no_panic', 'Kernel panic' not in text())
        # Reuse terminal A after closing terminal B. A new QEMU starts epoch 1.
        restart = list(commands[1])
        restart[-1] = str(work / 'qemu-restart')
        with (work / 'terminal-B-restart.log').open('w') as log:
            second = subprocess.Popen(restart, stdin=subprocess.PIPE, stdout=log,
                                      stderr=subprocess.STDOUT)
            processes.append(second)
        def restarted():
            return (work / 'terminal-B-restart.log').read_text(errors='replace')
        wait_for(lambda: 'ZC_CONSOLE_READY' in restarted(), [processes[0], second])
        for card in range(args.cards):
            event = work / f'spike/card{card}/service/events.jsonl'
            def completed_again():
                rows = [json.loads(line) for line in event.read_text().splitlines()]
                return sum(e['event'] == 'exit' and e['exit_code'] == 0 for e in rows) == 2
            wait_for(completed_again, [processes[0], second], 30)
            rows = [json.loads(line) for line in event.read_text().splitlines()]
            spawns = [e for e in rows if e['event'] == 'spawn']
            check(f'card{card}_new_QEMU_epoch1_accepted', len(spawns) == 2 and
                  spawns[0]['pid'] != spawns[1]['pid'] and spawns[1]['epoch'] == 1)
            check(f'card{card}_old_writer_reaped_before_restart',
                  any(e['event'] == 'reaped' and e['pid'] == spawns[0]['pid'] and
                      e['time_ns'] < spawns[1]['time_ns'] for e in rows))
        second.stdin.write(b'poweroff -f\n')
        second.stdin.flush()
        check('restarted_QEMU_clean_exit', second.wait(timeout=30) == 0)
        result['passed'] = True
    finally:
        stop(processes)
        save(work / 'results.json', result)
        print('Evidence:', work, flush=True)
    print('Customer two-terminal startup PASS', flush=True)


if __name__ == '__main__':
    main()
