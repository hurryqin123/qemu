#!/usr/bin/env python3
"""Check actual Spike-created harts and global DDR maps; no compute/session claim."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import time

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
sys.path.insert(0, str(REPO / 'zc_simulator/tools/p6'))
from config import load


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--spike', type=Path, required=True)
    ap.add_argument('--system-config', type=Path, required=True)
    ap.add_argument('--firmware', type=Path,
                    default=REPO / 'zc_simulator/simu/current/images/firmware.riscv')
    args = ap.parse_args()
    work = HERE / 'evidence' / f'model-topology-{time.time_ns()}'
    work.mkdir(parents=True)
    result = dict(passed=False, scope='model-construction-only', compute_tested=False,
                  qemu_model_session_tested=False, cases={},
                  sha256={str(p.resolve()): hashlib.sha256(p.read_bytes()).hexdigest()
                          for p in (args.spike, args.system_config, args.firmware)})
    try:
        for dies in (4, 8):
            cfg = load(HERE / f'profiles/{dies}die-dual-ep.json')
            case = work / f'{dies}die'
            case.mkdir()
            command = [str(args.spike.resolve()), '--runtime-func',
                       '--cfg-file=' + str(args.system_config.resolve())] + \
                      cfg.spike_topology_args() + ['--dump-dts', str(args.firmware.resolve())]
            (case / 'command.json').write_text(json.dumps(command, indent=2) + '\n')
            with (case / 'model.log').open('w') as log:
                run = subprocess.run(command, cwd=case, stdout=log,
                                     stderr=subprocess.STDOUT, timeout=60)
            text = (case / 'model.log').read_text(errors='replace')
            # This model labels nodes by processor index; reg carries mhartid.
            cpu_regs = re.findall(r'cpu@[0-9a-f]+\s*\{\s*device_type = "cpu";\s*'
                                  r'reg = <(0x[0-9a-f]+|[0-9]+)>;', text)
            harts = sorted(int(x, 0) for x in cpu_regs)
            expected = sorted((chip << 7) | (die << 5) | hart
                              for chip in range(cfg.chip_num) for die in range(4)
                              for hart in (0, 1, 2, 16, 17, 18, 19))
            memories = [int(x, 16) for x in re.findall(r'memory@([0-9a-f]+)\s*\{', text)]
            bases = [r['base'] for r in cfg.regions()]
            checks = dict(exit_zero=run.returncode == 0,
                          processor_count=len(harts) == 7 * dies,
                          encoded_hart_ids=harts == expected,
                          all_ddr_regions=all(base in memories for base in bases))
            result['cases'][f'{dies}die'] = dict(checks=checks, harts=harts,
                                                 memory_bases=memories)
            if not all(checks.values()):
                raise RuntimeError(f'{dies}die model topology failed: {checks}')
            print(f'{dies}die: {len(harts)} processors, encoded hart/global DDR maps PASS', flush=True)
        result['passed'] = True
    finally:
        (work / 'results.json').write_text(json.dumps(result, indent=2) + '\n')
        print('Evidence:', work, flush=True)


if __name__ == '__main__':
    main()
