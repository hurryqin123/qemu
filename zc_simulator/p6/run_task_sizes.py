#!/usr/bin/env python3
"""Local P6 large task boundaries, real CP segmentation and capability checks."""
import argparse
import hashlib
from pathlib import Path
import time

from p6_cluster import Lab, BUILD, HERE, REPO, save, FORMAT_MAX_BYTES
from p6_layout import Layout, global_ddr
from multicard_platform import Platform


def exercise(work, args, dies, limit):
    layout = Layout(cards=2, dies=dies, pcie_gen=5)
    args.task_max_bytes = limit
    p = None
    checks, copies = {}, []

    def check(name, value):
        checks[name] = bool(value)
        if not value:
            raise AssertionError(name)

    try:
        p = Platform(work, args, dies, 2, layout=layout)
        p.install_layout(layout)
        lab = Lab(p, layout)
        routes = lab.routes()
        capability = limit or FORMAT_MAX_BYTES
        check('configured_capability_both_EP', all(p.read64reg(e, 0x480) == capability
                                                   for e in range(4)))
        # These are test samples, independent of the advertised capability.
        sample = min(limit or 65536, 65536)
        for size in sorted({32, 16384, 16416, 65504, 65536, 65568, sample, sample + 32}):
            for read in (False, True):
                value = lab.copy(dict(card=0, peer=1, source_die=0, die=dies - 1,
                                      chip=dies // 4 - 1, ep=int(read), size=size, read=read))
                copies.append(value)
                check(f'{size}_{read}_task_count', value['tasks'] == (size + capability - 1) // capability)
        # In-card multi-die traffic uses the same large task path, without PCIe.
        value = lab.copy(dict(card=0, peer=0, source_die=0, die=dies - 1, size=sample))
        copies.append(value)
        check('intracard_large', value['passed'])
        # One NPU owns the full task: this forces repeated CP instructions on
        # the same core and crosses the former uint16 byte-count boundary.
        source, dest = layout.target(0, 0), layout.target(dies - 1, 0)
        size = sample if limit else (1 << 20) + 32
        payload = hashlib.shake_256(b'p6-one-core-large').digest(size)
        # Keep QTest messages small; the transport is not the CP task boundary.
        for delta in range(0, size, 16384):
            p.local_write(0, source + delta, payload[delta:delta + 16384])
        for delta in range(0, size + 64, 16384):
            p.local_write(0, dest - 32 + delta, b'\x59' * min(16384, size + 64 - delta))

        def readback(ep, address, length):
            return b''.join(p.local_read(ep, address + delta, min(16384, length - delta))
                            for delta in range(0, length, 16384))
        before = p.rd(p.regs[1] + 0x478)
        lab.cp(0, 0, source, dest, size, mask=1 << 2)
        check('one_submission_one_completion_ACK', p.rd(p.regs[1] + 0x478) == before + 1 and
              p.rd(p.regs[1] + 0x444) == 1 and p.rd(p.regs[1] + 0x44c) == 0)
        for reader in (0, 1):
            check(f'one_core_readback_{reader}', readback(reader, dest - 32, size + 64) ==
                  b'\x59' * 32 + payload + b'\x59' * 32)
        diagnostic = p.local_read(0, 0x20200000, 0x480)
        u32 = lambda off: int.from_bytes(diagnostic[off:off + 4], 'little')
        counts = [u32(0x200 + s * 4) for s in range(dies * 6)]
        sizes = [u32(0x100 + s * 4) for s in range(dies * 6)]
        check('full_32bit_byte_diagnostics', sizes[2] == size and sum(sizes) == size)
        check('full_64bit_byte_diagnostics', int.from_bytes(diagnostic[0x310:0x318], 'little') == size)
        check('real_CP_instruction_count', counts[2] == (size + 16383) // 16384 and
              sum(counts) == counts[2])
        check('legacy_counter_saturates_without_wrap', int.from_bytes(diagnostic[0x84:0x86], 'little') ==
              min(size, 65535))
        # Rejected tasks cannot consume sequence/credit or alter the target.
        rejected = [('over_limit', limit + 32, dest)] if limit else []
        rejected += [('zero_length', 0, dest),
                     ('unaligned_length', 36, dest),
                     ('stack_overlap', 65536, global_ddr(dies - 1) + 0xf9ffe0)]
        for label, length, address in rejected:
            base = p.regs[1]
            sequence = p.rd(base + 0x478)
            for off, value in ((0x418, 4), (0x420, source), (0x428, address), (0x438, 0)):
                p.reg64(1, off, value)
            for off, value in ((0x410, 9999), (0x414, 2), (0x430, length // 4),
                               (0x434, 0), (0x40c, 0), (0x440, 1)):
                p.wr(base + off, value)
            check('reject_' + label, p.rd(base + 0x40c) == 3 and
                  p.rd(base + 0x478) == sequence and p.rd(base + 0x444) == 1)
        check('rejections_preserve_data', readback(0, dest, size) == payload)
        check('routes_unchanged', lab.routes() == routes)
        check('healthy_after_rejections', lab.status()['healthy'])
        return dict(passed=True, dies=dies, limit=limit, checks=checks, copies=copies,
                    one_core_bytes=size, one_core_CP_instructions=counts[2])
    finally:
        if p:
            p.close()
        save(work / 'partial.json', dict(checks=checks, copies=copies))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--qemu', type=Path, default=REPO / 'build/qemu-system-x86_64')
    parser.add_argument('--spike', type=Path, default=BUILD / 'objects/spike')
    parser.add_argument('--system-config', type=Path,
                        default=BUILD / 'source/riscv-isa-sim/smart/sm_system.cfg')
    parser.add_argument('--cc', type=Path, default=Path('/data/nuclei/gcc/bin/riscv64-unknown-elf-gcc'))
    parser.add_argument('--task-mailbox', action='store_true', help='use CP mailbox completion firmware')
    args = parser.parse_args()
    args.pcie_gen = 5
    work = HERE / 'evidence' / f'task-sizes-{time.time_ns()}'
    work.mkdir()
    files = [Path(__file__), REPO / 'hw/misc/zc-pcie-p6.c',
             REPO / 'include/hw/misc/zc-p6-task.h', HERE / 'runtime/host_tasks.c', args.qemu, args.spike]
    result = dict(passed=False, cases={}, task_mailbox=args.task_mailbox,
                  sha256={str(p): hashlib.sha256(p.read_bytes()).hexdigest()
                                                for p in files})
    try:
        for dies, limit in ((4, 0), (8, 0), (8, 65536), (4, 16384)):
            name = f'{dies}die-{limit}'
            folder = work / name
            folder.mkdir()
            result['cases'][name] = exercise(folder, args, dies, limit)
            print(name, 'PASS', flush=True)
        result['passed'] = True
    finally:
        save(work / 'results.json', result)
        print('Evidence:', work, flush=True)


if __name__ == '__main__':
    main()
