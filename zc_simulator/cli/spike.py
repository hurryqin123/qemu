#!/usr/bin/env python3
"""Run independent Spike instances, or QEMU-compatible backend services."""
from pathlib import Path
import os
import shlex
import signal
import subprocess
import sys
import tempfile
import threading

from common import REPO, inputs, parser, save


def main():
    ap = parser(__doc__)
    ap.add_argument('--mode', choices=('standalone', 'backend'), default='standalone')
    ap.add_argument('--cards', type=int, choices=(1, 2, 8), default=1,
                    help='One model process per card/instance (P5 single die; P6 selected topology)')
    ap.add_argument('-d', '--debug', action='store_true',
                    help='Spike debugger: current terminal in standalone; cli/debug.py in backend')
    ap.add_argument('--platform', choices=('p5', 'p6'), default='p5')
    ap.add_argument('--dies', type=int, choices=(4, 8), help='P6 dies per card')
    ap.add_argument('--pcie-gen', type=int, choices=(4, 5), default=4)
    ap.add_argument('--cfg', type=Path, help='P6 BIN/entry/DDR configuration')
    ap.add_argument('--die', type=int, default=0, help='P6 target die for BIN arguments')
    ap.add_argument('--spike', type=Path, help='P6 isolated model binary')
    ap.add_argument('--system-config', type=Path, help='P6 model system configuration')
    ap.add_argument('--cc', type=Path, default=Path('/data/nuclei/gcc/bin/riscv64-unknown-elf-gcc'))
    args = ap.parse_args()
    if args.platform == 'p6':
        sys.path.insert(0, str(REPO / 'zc_simulator/p6'))
        from customer_launch import spike_main
        return spike_main(ap, args)
    if args.dies is not None or args.cfg or args.die or args.spike or args.system_config or args.pcie_gen != 4:
        ap.error('multi-die/model/config options require --platform p6')
    if args.debug and args.mode == 'standalone' and args.cards != 1:
        ap.error('standalone -d requires --cards 1')
    if args.mode == 'backend' and args.cores == 'npu':
        ap.error('QEMU backend currently supports --cores both or mcu; use standalone for npu-only')
    if args.cores == 'mcu' and args.npu_bin:
        ap.error('--npu-bin requires --cores both or npu')
    if args.cores == 'npu' and args.mcu_bin:
        ap.error('--mcu-bin requires --cores both or mcu')
    work = args.work.resolve()
    work.mkdir(parents=True, exist_ok=False)
    done = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: done.set())
    processes = []
    with tempfile.TemporaryDirectory(prefix='zc-manual-') as tmp:
        try:
            cards = []
            for i in range(args.cards):
                card = work / f'card{i}'
                config = inputs(args, card)
                if args.debug and args.mode == 'backend':
                    config['debug_socket'] = str(Path(tmp) / f'debug{i}.sock')
                path = card / 'backend.json'
                save(path, config)
                if args.mode == 'standalone':
                    command = [config['spike']] + (['-d'] if args.debug else []) + [
                               '--isa=' + config['isa'], '--runtime-func',
                               config['firmware'], '-cfg', config['cfg']]
                    script = card / 'run-spike.sh'
                    script.write_text('#!/bin/sh\ncd ' + shlex.quote(str(card)) +
                                      '\nexec ' + shlex.join(command) + '\n')
                    script.chmod(0o755)
                else:
                    sock = Path(tmp) / f'card{i}.sock'
                    command = [sys.executable, str(REPO / 'zc_simulator/tools/p1/service.py'),
                               '--socket', str(sock), '--config', str(path), '--work', str(card),
                               '--card', str(i)]
                    cards.append(dict(socket=str(sock), config=str(path),
                                      **({'debug_socket': config['debug_socket']} if args.debug else {})))
                save(card / 'command.json', command)
                if args.debug and args.mode == 'standalone':
                    print('Spike command: ' + shlex.join(command), flush=True)
                    print(f'Rerun: {card / "run-spike.sh"}', flush=True)
                    # Replace the launcher: the debugger owns this terminal,
                    # including Ctrl+C, rather than the supervisor stop handler.
                    for sig in (signal.SIGINT, signal.SIGTERM):
                        signal.signal(sig, signal.SIG_DFL)
                    os.chdir(card)
                    os.execv(command[0], command)
                with (card / 'console.log').open('w') as log:
                    processes.append(subprocess.Popen(command, cwd=card, stdout=log,
                                                      stderr=subprocess.STDOUT))
            if args.mode == 'backend':
                import time
                for card, proc in zip(cards, processes):
                    end = time.monotonic() + 10
                    while not Path(card['socket']).exists():
                        if proc.poll() is not None or time.monotonic() > end:
                            raise RuntimeError('backend failed; see card*/console.log')
                        done.wait(.02)
                save(work / 'backends.json', dict(schema=1, bundle=str(args.bundle.resolve()),
                                                 cores=args.cores, cards=cards))
                print(f'BACKENDS_READY {work / "backends.json"}', flush=True)
            else:
                print(f'Spike processes: {[p.pid for p in processes]}; logs: {work}', flush=True)
            while not done.wait(.1):
                codes = [p.poll() for p in processes]
                if any(c is not None and c != 0 for c in codes):
                    raise RuntimeError(f'Spike/service exited {codes}; see {work}/card*/console.log')
                if all(c is not None for c in codes):
                    break
        finally:
            for proc in processes:
                if proc.poll() is None:
                    proc.terminate()
            for proc in processes:
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()


if __name__ == '__main__':
    main()
