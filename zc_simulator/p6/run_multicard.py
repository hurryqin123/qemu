#!/usr/bin/env python3
"""Real NPU CP -> SYS_PA -> outbound ATU -> switch -> inbound SYS_PA checks."""
import argparse
import hashlib
import json
from pathlib import Path
import time

from multicard_platform import Platform, HERE, REPO

from model_paths import BUILD
NOC = 3 << 39


def case(work, args, dies, count=2, chip0_ep=0):
    result = dict(passed=False, dies_per_card=dies, cards=count,
                  chip0_ep=chip0_ep, pcie_gen=args.pcie_gen, checks={})
    p = None
    serial = 0

    def check(name, ok):
        result['checks'][name] = bool(ok)
        if not ok:
            raise AssertionError(name)

    def wr(ep, off, value): p.wr(p.regs[ep] + off, value)
    def reg(ep, off): return p.rd(p.regs[ep] + off)
    def global_addr(die): return 0xc000000000 | die << 40
    def mask(chip): return sum(0x3c << (24 * chip + 6 * d) for d in range(4))
    def external(chip, low): return 1 << 44 | chip << 42 | 1 << 39 | low
    def egress(card, chip): return card * 2 + (1 if chip else chip0_ep)

    def stage(ep, source, dest, selected, size, gate=0):
        nonlocal serial
        serial += 1
        for off, value in ((0x418, selected), (0x420, source),
                           (0x428, dest), (0x438, gate)):
            p.reg64(ep, off, value)
        for off, value in ((0x410, serial), (0x414, 2), (0x430, size // 4),
                           (0x434, 0), (0x40c, 0)):
            wr(ep, off, value)
        sequence = reg(ep, 0x478) + 1
        wr(ep, 0x440, 1)
        return sequence

    def finish(ep, sequence, status=2, task_id=None):
        end = time.monotonic() + 30
        while not reg(ep, 0x44c):
            if p.proc.poll() is not None or time.monotonic() > end:
                raise TimeoutError(f'CP completion ep{ep} seq{sequence}')
            time.sleep(.005)
        check(f't{serial}_completion_identity',
              reg(ep, 0x450) == (serial if task_id is None else task_id) and reg(ep, 0x454) == status and
              reg(ep, 0x464) == sequence)
        wr(ep, 0x470, sequence)
        check(f't{serial}_completion_ack', reg(ep, 0x444) == 1)

    def route(card, chip, peer, peer_ep, die, *, low=0x10000000,
              offset=0x600000, size=16384, entry=0):
        src = egress(card, chip)
        dst = peer * 2 + peer_ep
        pciaddr = p.peers[dst] + 0x100000 + entry * 0x10000
        target = global_addr(die) + offset
        p.atu(src, entry, NOC | low, (NOC | low) + size - 1, pciaddr)
        p.atu(dst, entry, pciaddr, pciaddr + size - 1, target, inbound=True)
        return external(chip, low), target, src, dst, pciaddr

    def copy(card, peer, chip, die, size, read=False):
        addr, target, src, dst, pciaddr = route(card, chip, peer,
                                               (die + chip) % 2, die)
        submit_ep = card * 2 + 1 - (src % 2)
        local = global_addr((chip * 4 + die + 1) % dies) + 0x800000
        values = bytes((i * 31 + serial * 7 + card + die) & 255 for i in range(size))
        source, dest = (addr, local) if read else (local, addr)
        source_card, source_ep = (peer, dst) if read else (card, submit_ep)
        dest_ep, dest_addr = (submit_ep, local) if read else (dst, target)
        source_addr = target if read else local
        p.local_write(source_ep, source_addr - 32, b'\x37' * 32 + values + b'\x73' * 32)
        p.local_write(dest_ep, dest_addr - 32, b'\x59' * (size + 64))
        before = p.read64reg(src, 0x508)
        bytes_before = p.read64reg(src, 0x510)
        sibling_before = p.read64reg(card * 2 + 1 - src % 2, 0x508)
        sequence = stage(submit_ep, source, dest, mask(chip), size)
        check(f't{serial}_accepted', reg(submit_ep, 0x40c) == 0)
        finish(submit_ep, sequence)
        check(f't{serial}_destination_bytes_and_guards',
              p.local_read(dest_ep, dest_addr - 32, size + 64) == b'\x59' * 32 + values + b'\x59' * 32)
        check(f't{serial}_source_unchanged',
              p.local_read(source_ep, source_addr - 32, size + 64) == b'\x37' * 32 + values + b'\x73' * 32)
        check(f't{serial}_egress_selected_by_chip_not_submit_ep',
              p.read64reg(src, 0x508) > before and
              p.read64reg(src, 0x510) - bytes_before == size and
              p.read64reg(card * 2 + 1 - src % 2, 0x508) == sibling_before)
        last = p.read64reg(src, 0x520)
        delta = last - addr
        check(f't{serial}_actual_four_address_domains',
              0 <= delta < size and p.read64reg(src, 0x528) == (NOC | (last & ((1 << 39) - 1))) and
              p.read64reg(src, 0x530) == pciaddr + delta and
              p.read64reg(src, 0x538) == target + delta)
        check(f't{serial}_completion_owned_by_submit_ep', reg(src, 0x44c) == 0)

    try:
        p = Platform(work, args, dies, count, chip0_ep)
        for ep in range(count * 2):
            check(f'ep{ep}_p2p_opt_in', reg(ep, 0x500) == 1)
        # Both directions, both source chips, every destination die, both EPs.
        for card in range(count):
            for peer in range(count):
                if peer == card: continue
                for chip in range(dies // 4):
                    for die in range(dies if count == 2 else 1):
                        copy(card, peer, chip, die, (32, 544, 16384)[(die + chip) % 3])
                    copy(card, peer, chip, dies - 1, 544, read=True)
        if count > 2:
            # Two simultaneously installed windows, same target SYS_PA on
            # different physical cards. SYSID stays 1 for both destinations.
            local = global_addr(0) + 0xb00000
            values = []
            windows = []
            for peer in (1, 2):
                addr, target, src, dst, pciaddr = route(
                    0, 0, peer, 0, 0, low=(peer + 1) * 0x10000000, entry=peer,
                    offset=0xc00000)
                windows.append(addr)
            for peer, addr in enumerate(windows, 1):
                value = bytes([0x40 + peer]) * 64
                values.append(value)
                p.local_write(0, local, value)
                seq = stage(1, local, addr, mask(0), 64)
                finish(1, seq)
            check('software_low39_windows_select_different_cards_same_SYS_PA',
                  p.local_read(2, target, 64) == values[0] and
                  p.local_read(4, target, 64) == values[1])
        if count == 2:
            # Opposite card models can execute external CP at the same time.
            pending = []
            for card in (0, 1):
                addr, target, src, dst, pciaddr = route(card, 0, 1 - card, 0, 0)
                local = global_addr(0) + 0xd00000
                gate = global_addr(0) + 0xe00000
                value = bytes([0x91 + card]) * 544
                p.local_write(card * 2, local, value)
                p.local_write(card * 2, gate, bytes(4))
                pending.append((card * 2 + 1, local, addr, gate, dst, target, value))
            tasks = []
            for ep, local, addr, gate, dst, target, value in pending:
                seq = stage(ep, local, addr, mask(0), len(value), gate)
                tasks.append((ep, seq, serial, dst, target, value))
            for ep, local, addr, gate, dst, target, value in pending:
                p.local_write(ep, gate, (1).to_bytes(4, 'little'))
            for ep, seq, task_id, dst, target, value in tasks:
                finish(ep, seq, task_id=task_id)
                check(f'concurrent_CP_from_card{ep // 2}',
                      p.local_read(dst, target, len(value)) == value)
            addr, target, src, dst, pciaddr = route(0, 0, 1, 0, dies - 1)
            local = global_addr(0) + 0x800000
            poison = b'\x8a' * 64
            p.local_write(dst, target, poison)

            def reject(name, source=local, dest=None, selected=None, size=64):
                previous = reg(1, 0x478)
                stage(1, source, addr if dest is None else dest,
                      mask(0) if selected is None else selected, size)
                check(name, reg(1, 0x40c) == 3 and reg(1, 0x478) == previous and
                      reg(1, 0x444) == 1 and p.local_read(dst ^ 1, target, 64) == poison)

            reject('sysid2_rejected', dest=addr + (1 << 44))
            reject('external_nonzero_exit_die_rejected', dest=addr + (1 << 40))
            reject('external_without_global_rejected', dest=addr & ~(1 << 39))
            reject('external_invalid_own_chip_rejected', dest=external(2, 0x10000000))
            reject('external_mcu_rejected', selected=1)
            if dies == 8:
                reject('external_issuer_chip_mismatch_rejected', selected=mask(1))
                reject('external_mixed_chip_mask_rejected', selected=mask(0) | mask(1))
            p.atu(src, 0, NOC | 0x10000000, (NOC | 0x10000000) + 31, pciaddr)
            reject('outbound_limit_rejects_cross_entry')
            p.atu(src, 1, (NOC | 0x10000000) + 64, (NOC | 0x10000000) + 95, pciaddr + 64)
            reject('outbound_hole_rejected', dest=addr + 32, size=32)
            p.atu(src, 0, NOC | 0x10000000, (NOC | 0x10000000) + 16383, pciaddr)
            p.atu(src, 1, 0, 0, 0, enabled=False)
            p.atu(dst, 0, pciaddr, pciaddr + 31, target, inbound=True)
            reject('inbound_limit_rejects_cross_entry')
            for name, invalid in [('inbound_without_GA', target & ~(1 << 39)),
                                  ('inbound_external_domain', target | 1 << 44),
                                  ('inbound_invalid_chip', target | 2 << 42)]:
                p.atu(dst, 0, pciaddr, pciaddr + 16383, invalid, inbound=True)
                reject(name)
            p.atu(dst, 0, pciaddr, pciaddr + 16383, target, inbound=True)
            p.cfgwrite(src, 4, 2)
            reject('source_bus_master_disabled')
            p.cfgwrite(src, 4, 6)
            p.config(2, (src + 1) * 8, 4, 2)
            reject('source_upstream_bridge_bus_master_disabled')
            p.config(2, (src + 1) * 8, 4, 6)
            p.cfgwrite(dst, 4, 4)
            # Disabling Memory Space also hides this EP's control BAR; inspect
            # its sibling for shared DDR while source reports the rejection.
            reject('destination_memory_decode_disabled')
            p.cfgwrite(dst, 4, 6)
            # A peer route must traverse the programmed destination bridge window.
            p.config(2, (dst + 1) * 8, 0x28, 0xffffffff)
            reject('destination_bridge_window_disabled')
            p.config(2, (dst + 1) * 8, 0x28, p.peers[dst] >> 32)
            p.atu(src, 0, NOC | 0x10000000, (NOC | 0x10000000) + 16383,
                  p.peers[0] + 0x100000)
            reject('self_card_pcie_route_rejected')
            # Intracard die1 remains sysid0 DDR, even inside the old NOC range.
            source, dest = global_addr(0) + 0x900000, global_addr(1) + 0x900000
            p.local_write(0, source, bytes(range(32)))
            seq = stage(1, source, dest, mask(0), 32)
            finish(1, seq)
            check('sysid0_die1_not_misrouted_to_pcie', p.local_read(0, dest, 32) == bytes(range(32)))
            # Pin route configuration for an active gated CP; reject after FLR.
            addr, target, src, dst, pciaddr = route(0, 0, 1, 0, 0)
            gate = global_addr(0) + 0xa00000
            p.local_write(0, gate, bytes(4))
            seq = stage(1, local, addr, mask(0), 64, gate)
            end = time.monotonic() + 10
            while not reg(1, 0x474) or p.local_read(0, 0x20200018, 4) != (4).to_bytes(4, 'little'):
                if time.monotonic() > end: raise TimeoutError('gated task start')
                time.sleep(.005)
            p.flr(dst)
            p.restore(dst)
            p.atu(dst, 0, pciaddr, pciaddr + 16383, target, inbound=True)
            p.local_write(0, gate, (1).to_bytes(4, 'little'))
            finish(1, seq, status=3)
            check('peer_FLR_invalidates_active_CP', reg(1, 0x24) == 4 and reg(1, 0x2c) == 9)
            check('peer_FLR_keeps_other_card_alive', reg(dst, 0x408) == 1)
            # Restart reaps old producer and obtains fresh proxy/backing/epoch.
            wr(1, 0x28, 1)
            p.wait_ready()
            copy(0, 1, 0, 0, 544)
            check('CP_recovers_after_source_session_restart', reg(1, 0x1c) == 2)
            addr, target, src, dst, pciaddr = route(0, 0, 1, 0, 0)
            p.local_write(0, gate, bytes(4))
            p.local_write(dst, target, poison)
            seq = stage(1, local, addr, mask(0), 64, gate)
            end = time.monotonic() + 10
            while not reg(1, 0x474) or p.local_read(0, 0x20200018, 4) != (4).to_bytes(4, 'little'):
                if time.monotonic() > end: raise TimeoutError('second gated task start')
                time.sleep(.005)
            p.atu(src, 0, NOC | 0x10000000, (NOC | 0x10000000) + 16383, pciaddr + 32)
            p.atu(src, 0, NOC | 0x10000000, (NOC | 0x10000000) + 16383, pciaddr)
            p.local_write(0, gate, (1).to_bytes(4, 'little'))
            finish(1, seq, status=3)
            check('ATU_change_then_restore_invalidates_active_CP',
                  reg(1, 0x2c) == 9 and p.local_read(dst, target, 64) == poison)
            wr(1, 0x28, 1)
            p.wait_ready()
            copy(0, 1, 0, 0, 32)
        logs = []
        for card in range(count):
            for log in (work / f'card{card}/service').glob('epoch-*/spike.log'):
                text = log.read_text(errors='replace')
                logs.append(dict(path=str(log.relative_to(work)),
                                 CP_decodes=text.count('[Decode] DMA insn info:'),
                                 proxy_enabled='P6 PCIe SYS_PA proxy enabled' in text))
        result['model_logs'] = logs
        check('all_model_epochs_enable_proxy', all(v['proxy_enabled'] for v in logs))
        check('all_model_epochs_execute_real_DMA_CP', all(v['CP_decodes'] > 0 for v in logs))
        result['passed'] = True
    finally:
        if p: p.close()
        (work / 'results.json').write_text(json.dumps(result, indent=2) + '\n')
    return result


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--qemu', type=Path, default=REPO / 'build/qemu-system-x86_64')
    ap.add_argument('--spike', type=Path, default=BUILD / 'objects/spike')
    ap.add_argument('--system-config', type=Path, default=BUILD / 'source/riscv-isa-sim/smart/sm_system.cfg')
    ap.add_argument('--cc', type=Path, default=Path('/data/nuclei/gcc/bin/riscv64-unknown-elf-gcc'))
    ap.add_argument('--pcie-gen', type=int, choices=(4, 5), default=4)
    ap.add_argument('--task-mailbox', action='store_true', help='use CP mailbox completion firmware')
    ap.add_argument('--case', choices=['all', '4die', '8die', '8cards', '4die-ep1'], default='all')
    args = ap.parse_args()
    work = HERE / 'evidence' / f'multicard-{time.time_ns()}'
    work.mkdir(parents=True)
    result = dict(passed=False, scope='functional-real-NPU-CP-PCIe-switch', cases={},
                  task_mailbox=args.task_mailbox,
                  qemu_sha256=hashlib.sha256(args.qemu.read_bytes()).hexdigest(),
                  spike_sha256=hashlib.sha256(args.spike.read_bytes()).hexdigest())
    try:
        for name, dies, count, ep in [('4die', 4, 2, 0), ('8die', 8, 2, 0),
                                      ('8cards', 8, 8, 0), ('4die-ep1', 4, 2, 1)]:
            if args.case not in ('all', name): continue
            folder = work / name
            folder.mkdir()
            result['cases'][name] = case(folder, args, dies, count, ep)
            print(name, len(result['cases'][name]['checks']), 'PASS', flush=True)
        result['passed'] = True
    finally:
        (work / 'results.json').write_text(json.dumps(result, indent=2) + '\n')
        print('Evidence:', work, flush=True)


if __name__ == '__main__':
    main()
