#!/usr/bin/env python3
"""Exercise the actual Spike adapter's rejection of malformed DDR descriptors."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import resource
import subprocess
import sys
import time

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / 'tools/p6'))
from config import load


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--spike', type=Path, required=True)
    ap.add_argument('--system-config', type=Path, required=True)
    ap.add_argument('--firmware', type=Path,
                    default=HERE.parent / 'simu/current/images/firmware.riscv')
    args = ap.parse_args()
    # The simulator reports uncaught configuration exceptions; avoid core files.
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    work = HERE / 'evidence' / f'adapter-errors-{time.time_ns()}'
    work.mkdir(parents=True)
    result = dict(passed=False, checks={}, scope='Spike-shared-DDR-validation',
                  spike_sha256=hashlib.sha256(args.spike.read_bytes()).hexdigest(),
                  source_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest())
    owned = []

    def memory(size, sealed=True):
        fd = os.memfd_create('p6-adapter-test', os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
        owned.append(fd)
        os.ftruncate(fd, size)
        if sealed:
            fcntl.fcntl(fd, fcntl.F_ADD_SEALS,
                        fcntl.F_SEAL_GROW | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_SEAL)
        return fd

    try:
        for dies in (4, 8):
            cfg = load(HERE / f'profiles/{dies}die-dual-ep.json')
            regions = cfg.regions()
            fds = [memory(r['size']) for r in regions]
            specs = [(r['base'], r['size'], fd) for r, fd in zip(regions, fds)]
            readonly = os.open(f'/proc/self/fd/{fds[0]}', os.O_RDONLY | os.O_CLOEXEC)
            owned.append(readonly)
            cases = {
                'valid': (specs, [], True),
                'missing': (specs[:-1], [], False),
                'duplicate_base': (specs + [specs[0]], [], False),
                'alias_fd': (specs[:2] + [(specs[2][0], specs[2][1], fds[1])] + specs[3:], [], False),
                'readonly': ([(specs[0][0], specs[0][1], readonly)] + specs[1:], [], False),
                'unsealed': ([(specs[0][0], specs[0][1], memory(specs[0][1], False))] + specs[1:], [], False),
                'wrong_size': ([(specs[0][0], specs[0][1], memory(specs[0][1] - 4096))] + specs[1:], [], False),
                'wrong_topology': (specs, ['--dieid-bw=3'], False),
                'unknown_region': (specs[:-1] + [(0xdead000, specs[-1][1], fds[-1])], [], False),
            }
            for name, (entries, extra, valid) in cases.items():
                command = [str(args.spike.resolve()), '--runtime-func',
                           '--cfg-file=' + str(args.system_config.resolve()),
                           *cfg.spike_topology_args(), *extra,
                           *(f'--p6-shared-ddr={base:x}:{size:x}:{fd}'
                             for base, size, fd in entries),
                           '--dump-dts', str(args.firmware.resolve())]
                run = subprocess.run(command, pass_fds=sorted({s[2] for s in entries}),
                                     cwd=work, capture_output=True, timeout=30)
                key = f'{dies}die-{name}'
                (work / f'{key}.log').write_bytes(run.stdout + run.stderr)
                (work / f'{key}-command.json').write_text(json.dumps(command, indent=2) + '\n')
                result['checks'][key] = ((run.returncode == 0) if valid else
                                         run.returncode != 0 and
                                         (b'P6 shared DDR' in run.stderr or
                                          b'invalid/duplicate --p6-shared-ddr' in run.stderr))
                if not result['checks'][key]:
                    raise AssertionError(key)
        result['passed'] = True
        print(f'{len(result["checks"])} adapter checks PASS', flush=True)
    finally:
        for fd in owned:
            os.close(fd)
        (work / 'results.json').write_text(json.dumps(result, indent=2) + '\n')
        print('Evidence:', work, flush=True)


if __name__ == '__main__':
    main()
