#!/usr/bin/env python3
"""Short failure/recovery checks for CP outside the demo task queue."""
import argparse
import json
from pathlib import Path
import struct
import time

from multicard_platform import HERE, REPO, Platform
from p6_cluster import BUILD, save
from p6_layout import Layout, global_ddr
from run_customer_image import build_images


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--qemu', type=Path, default=REPO / 'build/qemu-system-x86_64')
    ap.add_argument('--spike', type=Path, default=BUILD / 'objects/spike')
    ap.add_argument('--system-config', type=Path, default=BUILD / 'source/riscv-isa-sim/smart/sm_system.cfg')
    ap.add_argument('--cc', type=Path, default=Path('/data/nuclei/gcc/bin/riscv64-unknown-elf-gcc'))
    ap.add_argument('--access-trace', action='store_true')
    args = ap.parse_args()
    args.pcie_gen = 4
    layout = Layout(cards=2, dies=8)
    work = HERE / 'evidence' / f'firmware-pcie-{time.time_ns()}'
    work.mkdir()
    result = dict(passed=False, checks={})
    platform = None

    def check(name, ok):
        result['checks'][name] = bool(ok)
        if not ok:
            raise AssertionError(name)

    def wait(name, predicate):
        end = time.monotonic() + 20
        while not predicate():
            if time.monotonic() > end:
                raise TimeoutError(name)
            time.sleep(.01)

    try:
        monitor = build_images(work, args.cc)
        platform = Platform(work, args, 8, 2, layout=layout, firmware=monitor,
                            ready_address=0xdeadbeef, ready_value=0x12345678,
                            ready_mode='transport')
        p = platform
        check('demo_queue_off', all(p.rd(b + 0x408) == 0 for b in p.regs))
        source, target = global_ddr(7) + 0x600000, layout.target(7)
        external = layout.external(1, 1, 1, 7)
        expected = bytes((i * 37 + 9) & 255 for i in range(544))
        npu = (work / 'npu.bin').read_bytes()
        cases = ['valid', 'no_outbound', 'outbound_limit', 'inbound_limit',
                 'source_busmaster_off', 'destination_memory_off']
        for number, name in enumerate(cases, 1):
            p.install_layout(layout)
            p.local_write(0, global_ddr(7) + 0x1100000, npu)
            p.local_write(0, source, expected)
            p.local_write(3, target - 32, bytes([0x69]) * 608)
            p.local_write(0, global_ddr(7) + 0x500100, bytes(56))
            p.local_write(0, global_ddr(7) + 0x520000,
                          struct.pack('<5Q', source, external,
                                      global_ddr(7) - 0x4000000000 + 0x18019000, 544, number))
            if name == 'no_outbound':
                entry = next(e for e in layout.entries()['outbound'] if
                             e['card'] == 0 and e['ep'] == 1 and e['peer'] == 1 and e['peer_ep'] == 1)
                p.atu(1, entry['entry'], entry['base'], entry['limit'], entry['target'], enabled=False)
            elif name == 'outbound_limit':
                base = (3 << 39) | (external & ((1 << 39) - 1))
                p.atu(1, 3, base, base + 31, layout.bar(1, 1) + layout.inbound_offset +
                      7 * layout.window_size)
            elif name == 'inbound_limit':
                base = layout.bar(1, 1) + layout.inbound_offset + 7 * layout.window_size
                p.atu(3, 7, base, base + 31, target, inbound=True)
            elif name == 'source_busmaster_off':
                p.cfgwrite(1, 4, p.cfgread(1, 4) & ~4)
            elif name == 'destination_memory_off':
                p.cfgwrite(3, 4, p.cfgread(3, 4) & ~2)
            p.local_write(0, 0x20020100,
                          struct.pack('<8Q', number, 44, 0x4001100000, 0x4001210000,
                                      number, 0, 0, 0))
            if name == 'valid':
                wait(name, lambda: p.local_read(0, global_ddr(7) + 0x500108, 8) ==
                     struct.pack('<Q', number))
                check(name + '_data_guards', p.local_read(3, target - 32, 608) ==
                      bytes([0x69]) * 32 + expected + bytes([0x69]) * 32)
                check(name + '_actual_egress', p.read64reg(1, 0x510) == 544 and
                      p.read64reg(0, 0x510) == 0)
            else:
                wait(name, lambda: p.rd(p.regs[0] + 0x24) == 4)
                check(name + '_session_failed', p.rd(p.regs[0] + 0x2c) == 9)
                check(name + '_no_false_completion', p.rd(p.regs[0] + 8) == 0)
                if name == 'destination_memory_off':
                    p.cfgwrite(3, 4, 6)
                actual = p.local_read(3, target - 32, 608)
                if name in ('outbound_limit', 'inbound_limit'):
                    # A free-running CP can commit earlier valid proxy chunks.
                    check(name + '_only_valid_prefix', any(actual == bytes([0x69]) * 32 +
                          expected[:prefix] + bytes([0x69]) * (576 - prefix)
                          for prefix in range(33)))
                else:
                    check(name + '_destination_untouched', actual == bytes([0x69]) * 608)
            # Recovery must reinitialize the proxy and run without enabling demo tasks.
            p.wr(p.regs[0] + 0x28, 1)
            for ep in (0, 1):
                p.restore(ep)
            wait(name + '_recovery', lambda: p.rd(p.regs[0] + 0x24) == 2)
            check(name + '_epoch_recovered', p.rd(p.regs[0] + 0x1c) == number + 1 and
                  p.rd(p.regs[0] + 0x408) == 0)
        for card in (0, 1):
            events = [json.loads(line) for line in
                      (work / f'card{card}/service/events.jsonl').read_text().splitlines()]
            check(f'card{card}_transport_ready_without_firmware_word',
                  any(e['event'] == 'transport_ready' for e in events) and
                  not any(e['event'] == 'firmware_ready' for e in events))
        result['passed'] = True
    finally:
        if platform:
            platform.close()
        save(work / 'results.json', result)
        print('Evidence:', work, flush=True)
    print('Firmware PCIe failure/recovery PASS', flush=True)


if __name__ == '__main__':
    main()
