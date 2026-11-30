#!/usr/bin/env python3
"""Run unchanged simulator runtime BIN generators/config through the P6 CLI."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import time

from customer_launch import HERE, REPO, save, stop


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--die', type=int, choices=range(8), default=0)
    args = ap.parse_args()
    original = Path('/data/simulator/seal/sim_bak/simulator/riscv-tests/runtime_test/case_mcu0_npu3_split')
    work = HERE / 'evidence' / f'legacy-bins-die{args.die}-{time.time_ns()}'
    work.mkdir()
    result = dict(passed=False, die=args.die, checks={},
                  scope='unmodified-old-runtime-BIN; config adjusted only for selected die')
    try:
        for name in ('gen_runtime_mailbox_split_bins.pl', 'gen_runtime_mailbox_npu2npu_pingpong.pl',
                     'firmware_split.cfg'):
            shutil.copy2(original / name, work / name)
        with (work / 'generator.log').open('w') as log:
            subprocess.run(['perl', str(work / 'gen_runtime_mailbox_split_bins.pl')],
                           check=True, stdout=log, stderr=subprocess.STDOUT)
        if args.die:
            cfg = work / 'firmware_split.cfg'
            text = cfg.read_text().replace('[1, ', f'[{args.die * 32 + 1}, ').replace(
                '[19,', f'[{args.die * 32 + 19},')
            for address in (0x4100000000, 0x4000001000):
                text = text.replace(hex(address), hex((1 << 39) | args.die << 40 | address))
            cfg.write_text(text)
        result['input_hashes'] = {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
            for p in work.iterdir() if p.suffix in ('.pl', '.cfg', '.bin')}
        command = [sys.executable, str(REPO / 'zc_simulator/cli/spike.py'),
            '--platform', 'p6', '--dies', '8', '--cfg', str(work / 'firmware_split.cfg'),
            '--work', str(work / 'spike')]
        save(work / 'command.json', command)
        with (work / 'console.log').open('w') as log:
            completed = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT)
            try:
                completed.wait(timeout=45)
            finally:
                stop([completed])
        result['checks']['clean_exit'] = completed.returncode == 0
        output = (work / 'runtime_mailbox_split_cfg_out.bin').read_bytes()
        expected = (work / 'runtime_mailbox_npu2npu_pingpong_input.bin').read_bytes()
        a, b = struct.unpack_from('<II', expected)
        result['checks']['old_BINS_actual_IRQ_and_DDR_result'] = output == struct.pack('<II', b, a)
        log = (work / 'spike/card0/spike.log').read_text(errors='replace')
        result['checks']['two_real_worker_completions'] = log.count('exit, exit_code=0') == 2
        if not args.die:
            result['checks']['old_CFG_unchanged'] = (work / 'firmware_split.cfg').read_bytes() == \
                (original / 'firmware_split.cfg').read_bytes()
        if not all(result['checks'].values()):
            raise AssertionError(result['checks'])
        result['passed'] = True
    finally:
        save(work / 'results.json', result)
        print('Evidence:', work, flush=True)
    print('Unchanged old runtime BINs on P6 PASS', flush=True)


if __name__ == '__main__':
    main()
