#!/usr/bin/env python3
"""Verify the original CLI defaults still run the published P5 guest workload."""
import json
import subprocess
import sys
import time

from customer_launch import HERE, REPO, save, stop
from run_customer_launch import wait_for


def main():
    work = HERE / 'evidence' / f'legacy-launch-{time.time_ns()}'
    work.mkdir()
    result = dict(passed=False, checks={})
    processes = []
    commands = [[sys.executable, str(REPO / 'zc_simulator/cli/spike.py'),
                 '--mode', 'backend', '--cards', '2', '--work', str(work / 'spike')],
                [sys.executable, str(REPO / 'zc_simulator/cli/qemu.py'),
                 '--backends', str(work / 'spike/backends.json'), '--guest', 'test',
                 '--work', str(work / 'qemu')]]
    save(work / 'commands.json', commands)
    try:
        with (work / 'terminal-A.log').open('w') as log:
            processes.append(subprocess.Popen(commands[0], stdout=log, stderr=subprocess.STDOUT))
        wait_for(lambda: (work / 'spike/backends.json').exists(), processes, 30)
        with (work / 'terminal-B.log').open('w') as log:
            processes.append(subprocess.Popen(commands[1], stdin=subprocess.DEVNULL,
                                              stdout=log, stderr=subprocess.STDOUT))
        code = processes[-1].wait(timeout=180)
        log = (work / 'terminal-B.log').read_text(errors='replace')
        result['checks'] = dict(qemu_exit=code == 0,
            old_cli_defaults='platform' not in json.loads((work / 'spike/backends.json').read_text()),
            original_P5_workload='P5_BASE_PASS cards=2' in log,
            original_C_library='P5_C_LIBRARY_PASS' in log,
            guest_exit='P4_GUEST_EXIT=0' in log,
            no_panic='Kernel panic' not in log,
            original_backend_retained=processes[0].poll() is None)
        result['passed'] = all(result['checks'].values())
        if not result['passed']:
            raise AssertionError(result['checks'])
    finally:
        stop(processes)
        save(work / 'results.json', result)
        print('Evidence:', work, flush=True)
    print('Original P5 two-terminal workflow PASS', flush=True)


if __name__ == '__main__':
    main()
