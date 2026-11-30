#!/usr/bin/env python3
"""Exercise QEMU's experimental card-session parser using actual Unix packets."""
import argparse
import array
import json
import os
from pathlib import Path
import socket
import struct
import tempfile
import time

from run_memory import QTest, HERE, REPO
from run_global_p2p import digest
from config import load
from memory_export import MemoryExport

FRAME = struct.Struct('<8s6I')


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--qemu', type=Path, default=REPO / 'build/qemu-system-x86_64')
    args = ap.parse_args()
    work = HERE / 'evidence' / f'session-protocol-{time.time_ns()}'
    work.mkdir()
    result = dict(passed=False, scope='QEMU-session-protocol-only', cases={},
                  qemu_sha256=digest(args.qemu))
    try:
        for dies in (4, 8):
            cfg = load(HERE / f'profiles/{dies}die-dual-ep.json')
            for fault in ('wrong_epoch', 'wrong_card', 'reserved', 'duplicate_ready',
                          'unknown_type', 'short', 'oversize', 'ancillary',
                          'unexpected_pong', 'nonzero_exit', 'disconnect', 'no_ready'):
                name = f'{dies}die-{fault}'
                folder = work / name
                folder.mkdir()
                checks = result['cases'][name] = {}
                qemu = None
                with tempfile.TemporaryDirectory(prefix='p6-session-proto-') as tmp:
                    with MemoryExport(Path(tmp) / 'session') as receiver:
                        try:
                            qemu = QTest(folder, args.qemu.resolve(), cfg,
                                         session_socket=receiver.path, session_timeout_ms=300)
                            receiver.receive(cfg, session=True)
                            def frame(kind, card=0, epoch=1, sequence=0, detail=0, reserved=0):
                                return FRAME.pack(b'ZCP6CTL1', kind, card, epoch,
                                                  sequence, detail, reserved)
                            def states():
                                return [qemu.rd(base + 0x24) for base in qemu.regs]
                            def wait(state):
                                end = time.monotonic() + 3
                                while states() != [state, state]:
                                    if time.monotonic() > end:
                                        raise TimeoutError((name, states()))
                                    time.sleep(.005)
                            checks['starts_unavailable'] = all(qemu.rd(b + 8) == 0 for b in qemu.regs)
                            if fault != 'no_ready':
                                receiver.peer.send(frame(1))
                                wait(2)
                            payload = {
                                'wrong_epoch': frame(2, epoch=2),
                                'wrong_card': frame(2, card=1),
                                'reserved': frame(2, reserved=1),
                                'duplicate_ready': frame(1),
                                'unknown_type': frame(99),
                                'short': b'x',
                                'oversize': frame(2) + b'x',
                                'ancillary': frame(2),
                                'unexpected_pong': frame(4, sequence=0),
                                'nonzero_exit': frame(2, detail=23),
                            }
                            before = len(os.listdir(f'/proc/{qemu.proc.pid}/fd'))
                            if fault == 'disconnect':
                                receiver.peer.close()
                            elif fault == 'no_ready':
                                # Answer heartbeats but never signal firmware readiness.
                                end = time.monotonic() + 2
                                receiver.peer.settimeout(.05)
                                while states() != [4, 4] and time.monotonic() < end:
                                    try:
                                        packet = receiver.peer.recv(32)
                                        if not packet:
                                            break
                                        fields = FRAME.unpack(packet)
                                        receiver.peer.send(frame(4, sequence=fields[4]))
                                    except (socket.timeout, BrokenPipeError, ConnectionResetError):
                                        continue
                            elif fault == 'ancillary':
                                receiver.peer.sendmsg([payload[fault]], [
                                    (socket.SOL_SOCKET, socket.SCM_RIGHTS,
                                     array.array('i', receiver.fds * 4))])
                            else:
                                receiver.peer.send(payload[fault])
                            wait(4)
                            checks['both_failed_unavailable'] = all(qemu.rd(b + 8) == 0 for b in qemu.regs)
                            if fault == 'ancillary':
                                checks['rejected_fds_closed'] = len(os.listdir(
                                    f'/proc/{qemu.proc.pid}/fd')) == before - 1
                            if fault == 'no_ready':
                                checks['startup_deadline_not_extended_by_pongs'] = all(
                                    qemu.rd(b + 0x2c) == 4 for b in qemu.regs)
                            if fault == 'nonzero_exit':
                                checks['exit_detail_retained'] = all(qemu.rd(b + 0x30) == 23
                                                                     for b in qemu.regs)
                            if not all(checks.values()):
                                raise AssertionError((name, checks))
                        finally:
                            if qemu:
                                qemu.close()
        result['passed'] = True
        print(f'{len(result["cases"])} malformed-session cases PASS', flush=True)
    finally:
        (work / 'results.json').write_text(json.dumps(result, indent=2) + '\n')
        print('Evidence:', work, flush=True)


if __name__ == '__main__':
    main()
