#!/usr/bin/env python3
"""Hold real CP on every card, release together, verify fixed-route ring P2P."""
import argparse
import hashlib
import json
from pathlib import Path
import time

from multicard_platform import Platform, HERE, REPO
from p6_cluster import BUILD, save
from p6_layout import Layout, NOC, GLOBAL


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--cards', type=int, choices=(2, 8), default=8)
    ap.add_argument('--pcie-gen', type=int, choices=(4, 5), default=4)
    ap.add_argument('--qemu', type=Path, default=REPO / 'build/qemu-system-x86_64')
    ap.add_argument('--spike', type=Path, default=BUILD / 'objects/spike')
    ap.add_argument('--system-config', type=Path, default=BUILD / 'source/riscv-isa-sim/smart/sm_system.cfg')
    ap.add_argument('--cc', type=Path, default=Path('/data/nuclei/gcc/bin/riscv64-unknown-elf-gcc'))
    args = ap.parse_args()
    folder = HERE / 'evidence' / f'parallel-{time.time_ns()}'
    folder.mkdir()
    layout = Layout(cards=args.cards, pcie_gen=args.pcie_gen)
    result = dict(passed=False, cards=args.cards, checks={}, tasks=[],
                  qemu_sha256=hashlib.sha256(args.qemu.read_bytes()).hexdigest())
    p = None

    def check(name, value):
        result['checks'][name] = bool(value)
        if not value:
            raise AssertionError(name)

    def reg(ep, off):
        return p.rd(p.regs[ep] + off)

    def wait(predicate, name):
        end = time.monotonic() + 35
        while not predicate():
            if p.proc.poll() is not None or time.monotonic() > end:
                raise TimeoutError(name)
            time.sleep(.005)

    try:
        p = Platform(folder, args, 8, args.cards, layout=layout)
        p.install_layout(layout)
        for round_id in range(3):
            for read in (False, True):
                tasks = []
                for card in range(args.cards):
                    peer = (card + 1) % args.cards
                    chip = (card + round_id) % 2
                    ep = card % 2
                    die = (card + round_id) % 8
                    local_die = chip * 4
                    submit = card * 2 + 1 - chip
                    egress = card * 2 + chip
                    # Source/destination/gate occupy disjoint offsets even when
                    # this card is simultaneously another card's peer.
                    source_local = layout.target(local_die, 0x2000)
                    dest_remote = layout.target(die, 0x4000)
                    gate = layout.target(local_die, 0x8000)
                    if read:
                        source_local = layout.target(die, 0x2000)
                        dest_remote = layout.target(local_die, 0x4000)
                        external = layout.external(chip, peer, ep, die, 0x2000)
                        source, dest = external, dest_remote
                        src_ep, dst_ep = peer * 2 + ep, submit
                    else:
                        external = layout.external(chip, peer, ep, die, 0x4000)
                        source, dest = source_local, external
                        src_ep, dst_ep = submit, peer * 2 + ep
                    values = hashlib.shake_256(f'{round_id}:{read}:{card}'.encode()).digest(544)
                    p.local_write(src_ep, source_local - 32, b'\x37' * 32 + values + b'\x73' * 32)
                    p.local_write(dst_ep, dest_remote - 32, b'\x59' * (544 + 64))
                    p.local_write(submit, gate, bytes(4))
                    mask = sum(0x3c << (chip * 24 + d * 6) for d in range(4))
                    identity = round_id * 2 + int(read) + 1
                    task = dict(card=card, peer=peer, read=read, chip=chip, ep=ep,
                                die=die, submit=submit, egress=egress, gate=gate,
                                source=source, dest=dest, source_addr=source_local,
                                dest_addr=dest_remote, src_ep=src_ep, dst_ep=dst_ep,
                                id=identity, sequence=reg(submit, 0x478) + 1,
                                bytes_before=p.read64reg(egress, 0x510),
                                sibling_before=p.read64reg(egress ^ 1, 0x510), values=values)
                    for off, value in ((0x418, mask), (0x420, source),
                                       (0x428, dest), (0x438, gate)):
                        p.reg64(submit, off, value)
                    for off, value in ((0x410, identity), (0x414, 2), (0x430, 136),
                                       (0x434, 0), (0x40c, 0), (0x440, 1)):
                        p.wr(p.regs[submit] + off, value)
                    check(f'r{identity}_card{card}_accepted', reg(submit, 0x40c) == 0)
                    tasks.append(task)
                wait(lambda: all(reg(t['submit'], 0x474) == 1 for t in tasks), 'all active')
                check(f'r{identity}_all_cards_CP_in_flight_before_release',
                      all(reg(t['submit'], 0x44c) == 0 for t in tasks))
                for task in tasks:
                    p.local_write(task['submit'], task['gate'], (1).to_bytes(4, 'little'))
                wait(lambda: all(reg(t['submit'], 0x44c) for t in tasks), 'parallel completions')
                for t in tasks:
                    submit, egress = t['submit'], t['egress']
                    key = f'r{identity}_card{t["card"]}'
                    check(key + '_completion_identity', reg(submit, 0x450) == t['id'] and
                          reg(submit, 0x454) == 2 and reg(submit, 0x458) == 0 and
                          reg(submit, 0x464) == t['sequence'])
                    p.wr(p.regs[submit] + 0x470, t['sequence'])
                    check(key + '_ACK', reg(submit, 0x444) == 1)
                    for reader in (t['dst_ep'], t['dst_ep'] ^ 1):
                        check(key + f'_destination_ep{reader % 2}',
                              p.local_read(reader, t['dest_addr'] - 32, 608) ==
                              b'\x59' * 32 + t['values'] + b'\x59' * 32)
                    check(key + '_source_unchanged',
                          p.local_read(t['src_ep'] ^ 1, t['source_addr'] - 32, 608) ==
                          b'\x37' * 32 + t['values'] + b'\x73' * 32)
                    check(key + '_egress_bytes', p.read64reg(egress, 0x510) - t['bytes_before'] == 544 and
                          p.read64reg(egress ^ 1, 0x510) == t['sibling_before'])
                    original = t['source'] if read else t['dest']
                    last = p.read64reg(egress, 0x520)
                    delta = last - original
                    offset = 0x2000 if read else 0x4000
                    pci = layout.bar(t['peer'], t['ep']) + layout.inbound_offset + t['die'] * layout.window_size + offset
                    target = layout.target(t['die'], offset)
                    check(key + '_address_domains', 0 <= delta < 544 and
                          p.read64reg(egress, 0x528) == (NOC | (original & (GLOBAL - 1))) + delta and
                          p.read64reg(egress, 0x530) == pci + delta and
                          p.read64reg(egress, 0x538) == target + delta)
                    result['tasks'].append({k: v for k, v in t.items() if k != 'values'})
                print(f'round{round_id} {"pull" if read else "push"}: {args.cards} active CP PASS', flush=True)
        result['passed'] = True
    finally:
        if p:
            p.close()
        save(folder / 'results.json', result)
        print('Evidence:', folder, flush=True)


if __name__ == '__main__':
    main()
