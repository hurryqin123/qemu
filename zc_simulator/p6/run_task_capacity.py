#!/usr/bin/env python3
"""Validate large request fields and progress timeout with sparse backing.

This injects a firmware peer; it does not execute or copy large DMA payloads.
"""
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
from p6_cluster import FORMAT_MAX_BYTES, save

FRAME = struct.Struct('<8s6I')
BASE = 0x200000


def case(work, qemu_path, dies):
    cfg = load(HERE / f'profiles/{dies}die-dual-ep.json')
    checks, lengths = {}, []
    p = None
    pongs = 0

    def check(name, value):
        checks[name] = bool(value)
        if not value:
            raise AssertionError((dies, name))

    try:
        with tempfile.TemporaryDirectory(prefix='p6-capacity-') as tmp:
            with MemoryExport(Path(tmp) / 'session.sock') as memory:
                p = QTest(work, qemu_path, cfg, session_socket=memory.path,
                          session_timeout_ms=3000, task_queue=True, task_timeout_ms=300)
                memory.receive(cfg, session=True)

                def frame(kind, sequence=0):
                    return FRAME.pack(b'ZCP6CTL1', kind, 0, 1, sequence, 0, 0)

                def reg(off):
                    return p.rd(p.regs[0] + off)

                def reg64(off):
                    return reg(off) | reg(off + 4) << 32

                def wr(off, value):
                    p.wr(p.regs[0] + off, value)

                def put(off, value, width=4):
                    os.pwrite(memory.fds[0], value.to_bytes(width, 'little'), BASE + off)

                def pump():
                    nonlocal pongs
                    if select.select([memory.peer], [], [], 0)[0]:
                        packet = memory.peer.recv(32)
                        if packet:
                            fields = FRAME.unpack(packet)
                            memory.peer.send(frame(4, fields[4]))
                            pongs += 1
                    time.sleep(.002)

                def wait(name, predicate):
                    deadline = time.monotonic() + 5
                    while not predicate():
                        if time.monotonic() > deadline:
                            raise TimeoutError(name)
                        pump()

                memory.peer.send(frame(1))
                wait('session', lambda: reg(0x24) == 2)
                put(0x14, 0x50365452)
                wait('ready', lambda: reg(0x408))
                check('legacy16KiB', reg64(0x480) == 16384)
                put(0x5c, 1 << 20)
                check('previous1MiB_firmware', reg64(0x480) == 1 << 20)
                put(0x2c0, FORMAT_MAX_BYTES, 8)
                check('64bit_format_capacity', reg64(0x480) == FORMAT_MAX_BYTES)
                check('legacy32bit_capacity_saturates', reg(0x47c) == 0xffffffe0)
                configured = int.from_bytes(os.pread(memory.fds[0], 8, BASE + 0x2c8), 'little')
                check('default_quota_disabled', configured == FORMAT_MAX_BYTES)

                def submit(length):
                    sequence = reg(0x478) + 1
                    for off, value in ((0x418, 4),
                                       (0x420, cfg.regions()[1]['base'] + 0x2000000),
                                       (0x428, cfg.regions()[-1]['base'] + 0x2000000),
                                       (0x438, 0)):
                        p.reg64(0, off, value)
                    for off, value in ((0x410, sequence), (0x414, 2), (0x430, length // 4),
                                       (0x434, 0), (0x40c, 0), (0x440, 1)):
                        wr(off, value)
                    check(f'accepted_{length}', reg(0x40c) == 0 and reg(0x478) == sequence)
                    wait('active', lambda: reg(0x474) == 1)
                    return sequence

                for length in (32, (1 << 20) + 32, 100 << 20, 1 << 32, FORMAT_MAX_BYTES):
                    sequence = submit(length)
                    written = int.from_bytes(os.pread(memory.fds[0], 4, BASE + 0x48), 'little')
                    check(f'word_count_preserved_{length}', written * 4 == length)
                    put(0x18, 4)
                    if length >= 1 << 32:
                        put(0x310, 1 << 32, 8)
                        wait('progress64', lambda: reg64(0x488) == 1 << 32)
                    put(0x58, 0)
                    put(0x18, 2)
                    wait('injected completion', lambda: reg(0x44c))
                    check(f'identity_{length}', reg(0x464) == sequence and reg(0x454) == 2)
                    wr(0x470, sequence)
                    check(f'credit_{length}', reg(0x444) == 1)
                    lengths.append(length)

                # Non-aligned top word count must be rejected, never truncated.
                wr(0x430, 0xffffffff)
                wr(0x440, 1)
                check('nonaligned_word_max_rejected', reg(0x40c) == 3 and reg(0x444) == 1)
                sequence = submit(65536)
                put(0x18, 4)
                start = time.monotonic()
                for step in range(1, 7):
                    while time.monotonic() < start + step * .12:
                        pump()
                    put(0x310, step * 32, 8)
                    wait('progress observed', lambda: reg64(0x488) == step * 32)
                    check(f'progress_keeps_task_alive_{step}', reg(0x24) == 2 and not reg(0x44c))
                check('duration_exceeds_original_total_deadline', time.monotonic() - start > .6)
                wait('stalled task failed', lambda: reg(0x24) == 4)
                check('heartbeat_does_not_hide_stall', pongs > 0 and reg(0x2c) == 8)
                check('stall_completes_failed_with_identity', reg(0x44c) == 1 and
                      reg(0x454) == 3 and reg(0x464) == sequence)
        return dict(passed=True, checks=checks, accepted_lengths=lengths,
                    scope='injected firmware protocol only; no large payload execution')
    finally:
        if p:
            p.close()
        save(work / 'partial.json', dict(checks=checks, accepted_lengths=lengths))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--qemu', type=Path, default=REPO / 'build/qemu-system-x86_64')
    args = parser.parse_args()
    work = HERE / 'evidence' / f'task-capacity-{time.time_ns()}'
    work.mkdir()
    result = dict(passed=False, cases={}, qemu_sha256=digest(args.qemu),
                  source_sha256=digest(Path(__file__)))
    try:
        for dies in (4, 8):
            folder = work / f'{dies}die'
            folder.mkdir()
            result['cases'][f'{dies}die'] = case(folder, args.qemu, dies)
            print(dies, 'die capacity/progress PASS', flush=True)
        result['passed'] = True
    finally:
        save(work / 'results.json', result)
        print('Evidence:', work, flush=True)


if __name__ == '__main__':
    main()
