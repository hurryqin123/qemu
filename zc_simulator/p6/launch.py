#!/usr/bin/env python3
"""Prepare/run P6 memory experiments, optionally with a supervised DDR probe."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / 'zc_simulator/tools/p6'))
from config import load


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--profile', type=Path, required=True)
    ap.add_argument('--test-memory-only', action='store_true', required=True)
    ap.add_argument('--work', type=Path, required=True, help='New P6 run directory')
    ap.add_argument('--prepare-only', action='store_true')
    ap.add_argument('--session-socket', type=Path,
                    help='Already-listening experimental Spike supervisor socket')
    ap.add_argument('--session-timeout-ms', type=int, default=10000)
    ap.add_argument('--task-queue', action='store_true',
                    help='Enable the experimental Host XOR32 task interface')
    ap.add_argument('--task-timeout-ms', type=int, default=10000)
    ap.add_argument('--access-trace', action='store_true',
                    help='Log P6 BAR/DMA/proxy transactions to qemu.log (default: off)')
    args = ap.parse_args()
    try:
        config = load(args.profile)
        devices = config.qemu_devices(test_memory_only=args.test_memory_only)
    except ValueError as exc:
        ap.error(str(exc))
    if args.access_trace:
        devices[1] += ",access-trace=on"
    if args.session_socket:
        path = str(args.session_socket.resolve())
        if any(x in path for x in (',', '\n', '\r')) or len(path.encode()) >= 108:
            ap.error('session socket path contains a delimiter or exceeds Unix path limit')
        if not 100 <= args.session_timeout_ms <= 60000:
            ap.error('--session-timeout-ms must be 100..60000')
        devices[1] += (f',session-socket={path},'
                       f'session-timeout-ms={args.session_timeout_ms}')
    if not 100 <= args.task_timeout_ms <= 300000:
        ap.error('--task-timeout-ms must be 100..300000')
    if args.task_queue:
        if not args.session_socket:
            ap.error('--task-queue requires --session-socket')
        devices[1] += f',task-queue=on,task-timeout-ms={args.task_timeout_ms}'
    work = args.work.resolve()
    # Protect old runs and published artifacts, even when given a new subdir.
    protected = [REPO / 'zc_simulator/simu', REPO / 'zc_simulator/desktop',
                 REPO / 'build'] + [REPO / f'zc_simulator/p{i}' for i in range(6)]
    if any(work == p or p in work.parents for p in protected):
        ap.error('--work must be isolated from legacy runs and published artifacts')
    work.mkdir(parents=True, exist_ok=False)
    qemu = REPO / 'build/qemu-system-x86_64'
    command = [str(qemu), '-L', str(REPO / 'pc-bios'), '-machine', 'q35',
               '-accel', 'tcg', '-S', '-display', 'none', '-nodefaults',
               '-monitor', 'none', '-serial', 'none',
               '-qmp', f'unix:{work / "qmp.sock"},server=on,wait=off'] + devices
    manifest = config.describe()
    manifest.update(mode='memory-dma-experiment', command=command,
                    qemu_sha256=hashlib.sha256(qemu.read_bytes()).hexdigest(),
                    experimental_ddr_supervisor=bool(args.session_socket),
                    experimental_host_task_queue=args.task_queue,
                    task_timeout_ms=args.task_timeout_ms)
    (work / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n')
    print(f'P6 memory/DMA experiment; model_ready=0. Manifest: {work / "manifest.json"}',
          flush=True)
    if not args.prepare_only:
        with (work / 'qemu.log').open('w') as log:
            try:
                subprocess.run(command, stdout=log, stderr=subprocess.STDOUT, check=True)
            except KeyboardInterrupt:
                pass


if __name__ == '__main__':
    main()
