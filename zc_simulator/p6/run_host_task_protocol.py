#!/usr/bin/env python3
"""QEMU task protocol rejection via shared backing; no actual core execution."""
import argparse
import json
import os
from pathlib import Path
import select
import struct
import tempfile
import time

from run_memory import QTest, HERE, REPO
from run_global_p2p import digest
from config import load
from memory_export import MemoryExport

FRAME = struct.Struct('<8s6I')
BASE = 0x200000


def case(work, qemu_path, dies, fault):
    cfg = load(HERE / f'profiles/{dies}die-dual-ep.json')
    checks = {}
    qemu = None
    pongs = 0

    def check(name, value):
        checks[name] = bool(value)
        if not value:
            raise AssertionError((dies, fault, name))

    try:
        with tempfile.TemporaryDirectory(prefix='p6-task-proto-') as tmp:
            with MemoryExport(Path(tmp) / 'session.sock') as memory:
                qemu = QTest(work, qemu_path, cfg, session_socket=memory.path,
                             session_timeout_ms=3000, task_queue=True, task_timeout_ms=300)
                memory.receive(cfg, session=True)

                def frame(kind, sequence=0):
                    return FRAME.pack(b'ZCP6CTL1', kind, 0, 1, sequence, 0, 0)

                def reg(ep, off):
                    return qemu.rd(qemu.regs[ep] + off)

                def wr(ep, off, value):
                    qemu.wr(qemu.regs[ep] + off, value)

                def put(off, value, width=4):
                    os.pwrite(memory.fds[0], value.to_bytes(width, 'little'), BASE + off)

                def wait(name, predicate):
                    nonlocal pongs
                    end = time.monotonic() + 5
                    while not predicate():
                        if select.select([memory.peer], [], [], 0)[0]:
                            packet = memory.peer.recv(32)
                            if packet:
                                fields = FRAME.unpack(packet)
                                memory.peer.send(frame(4, fields[4]))
                                pongs += 1
                        if time.monotonic() > end:
                            raise TimeoutError((dies, fault, name))
                        time.sleep(.002)

                memory.peer.send(frame(1))
                wait('session running', lambda: reg(0, 0x24) == 2)
                check('lifecycle_alone_does_not_enable_tasks', reg(0, 0x408) == 0)
                wr(0, 0x440, 1)
                check('submit_without_task_firmware_rejected',
                      reg(0, 0x40c) == 1 and reg(0, 0x478) == 0)
                put(0x14, 0x50365452)
                wait('task ready', lambda: reg(0, 0x408) == 1)
                check('old_firmware_capability_falls_back_to_16KiB', reg(0, 0x47c) == 16384)
                put(0x5c, 1 << 20)
                check('new_firmware_capability_1MiB', reg(0, 0x47c) == 1 << 20)
                for ep in (0, 1):
                    wr(ep, 0x40c, 0)
                    wr(ep, 0x410, 99)
                    wr(ep, 0x414, 1)
                    qemu.reg64(ep, 0x418, 1 << (dies * 6 - 1))
                    qemu.reg64(ep, 0x420, cfg.regions()[1]['base'] + 0x400000)
                    qemu.reg64(ep, 0x428, cfg.regions()[-1]['base'] + 0x410000)
                    qemu.reg64(ep, 0x438, 0)
                    wr(ep, 0x430, 8)
                    wr(ep, 0x434, 123)
                wr(0, 0x440, 1)
                wait('EP0 active', lambda: reg(0, 0x474) == 1)
                wr(1, 0x440, 1)
                check('two_accepted_request_ids_isolated', reg(1, 0x448) == 1 and
                      reg(0, 0x478) == 1 and reg(1, 0x478) == 1)
                put(0x18, 4)
                fields = dict(card=(8, 1, 4), epoch=(12, 2, 4),
                              version=(4, 2, 4), ready=(0x14, 0, 4),
                              sequence=(0x1c, 2, 4), ep=(0x20, 1, 4),
                              ep_epoch=(0x24, 0xffffffff, 4), request=(0x28, 100, 4),
                              opcode=(0x2c, 2, 4), mask=(0x30, 1, 8),
                              source=(0x38, 0, 8), dest=(0x40, 0, 8),
                              words=(0x48, 9, 4), seed=(0x4c, 124, 4), gate=(0x50, 4, 8))
                if fault in fields:
                    put(*fields[fault])
                    put(0x18, 2)
                elif fault == 'done_nonzero':
                    put(0x58, 17)
                    put(0x18, 2)
                elif fault == 'unknown_state':
                    put(0x18, 99)
                elif fault == 'reported_error':
                    put(0x58, 0x55)
                    put(0x18, 3)
                elif fault != 'timeout':
                    raise ValueError(fault)
                if fault == 'reported_error':
                    wait('task error completion', lambda: reg(0, 0x44c) == 1)
                    check('reported_error_keeps_session_running', reg(0, 0x24) == 2 and
                          reg(0, 0x454) == 3 and reg(0, 0x458) == 0x55)
                    check('reported_error_keeps_ep1_task', reg(1, 0x448) == 1 or reg(1, 0x474) == 1)
                else:
                    wait('session failed', lambda: reg(0, 0x24) == 4)
                    reason = 8 if fault == 'timeout' else 7
                    check('task_protocol_failure_invalidates_both_eps', all(
                        reg(ep, 0x24) == 4 and reg(ep, 0x2c) == reason and reg(ep, 0x408) == 0
                        for ep in (0, 1)))
                    check('both_requests_complete_failed_with_own_identity', all(
                        reg(ep, 0x44c) == 1 and reg(ep, 0x450) == 99 and
                        reg(ep, 0x454) == 3 and reg(ep, 0x458) == reason
                        for ep in (0, 1)))
                    if fault == 'timeout':
                        check('heartbeats_cannot_postpone_task_deadline', pongs > 0 and
                              reg(0, 0x2c) != 4)
    finally:
        if qemu:
            qemu.close()
        (work / 'results.json').write_text(json.dumps(checks, indent=2) + '\n')
    return checks


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--qemu', type=Path, default=REPO / 'build/qemu-system-x86_64')
    args = ap.parse_args()
    work = HERE / 'evidence' / f'host-task-protocol-{time.time_ns()}'
    work.mkdir()
    result = dict(passed=False, cases={}, scope='QEMU-task-protocol-injection-no-core-execution',
                  qemu_sha256=digest(args.qemu), source_sha256=digest(Path(__file__)))
    try:
        for dies in (4, 8):
            for fault in ('card', 'epoch', 'version', 'ready', 'sequence', 'ep', 'ep_epoch',
                          'request', 'opcode', 'mask', 'source', 'dest', 'words', 'seed', 'gate',
                          'done_nonzero', 'unknown_state', 'timeout', 'reported_error'):
                name = f'{dies}die-{fault}'
                folder = work / name
                folder.mkdir()
                result['cases'][name] = case(folder, args.qemu.resolve(), dies, fault)
        result['passed'] = True
        print(f'{len(result["cases"])} task protocol cases PASS', flush=True)
    finally:
        (work / 'results.json').write_text(json.dumps(result, indent=2) + '\n')
        print('Evidence:', work, flush=True)


if __name__ == '__main__':
    main()
