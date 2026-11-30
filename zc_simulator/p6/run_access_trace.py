#!/usr/bin/env python3
"""Check opt-in P6 transaction logs against real data, faults and reset epochs."""
import argparse
import hashlib
import json
from pathlib import Path
import time

from run_memory import HERE, REPO, QTest
from config import load
from run_hardware import atu, start


def events(path):
    rows = []
    for line in path.read_text().splitlines():
        if line.startswith('{'):
            row = json.loads(line)
            if row.get('platform') == 'p6':
                rows.append(row)
    return rows


def case(work, qemu, enabled, dies):
    cfg = load(HERE / f'profiles/{dies}die-dual-ep.json')
    checks = {}

    def check(name, ok):
        checks[name] = bool(ok)
        if not ok:
            raise AssertionError(name)

    local = cfg.regions()[-1]['base'] + 0xa00000
    p = QTest(work, qemu, cfg, access_trace=enabled)
    try:
        for ep in (0, 1):
            p.window(ep, local)
            p.wr(p.windows[ep], 0xa1b2c3d4 + ep)
            check(f'ep{ep}_window_data', p.rd(p.windows[ep]) == 0xa1b2c3d4 + ep)
            # A claimed but too-short BAR2 region must reject, never fall through.
            atu(p, ep, 1, p.windows[ep], p.windows[ep] + 1, local, inbound=True)
            check(f'ep{ep}_BAR2_reject', p.rd(p.windows[ep]) == 0xffffffff)
            p.wr(p.regs[ep] + 0x300304, 0)
            # Three DMA chunks, read and write; verify every byte independently.
            data = bytes((i * 31 + ep) & 255 for i in range(8192))
            host = 0x12000003 + ep * 0x10000
            for offset in (0, 4096):
                p.write(host + offset, data[offset:offset+4096])
            b = start(p, ep, 1, host, local, len(data))
            p.step(6)
            check(f'ep{ep}_read_success', p.rd(b + 0x84) == 1)
            b = start(p, ep, 0, local, host + 0x4000, len(data))
            p.step(6)
            actual = p.read(host + 0x4000, 4096) + p.read(host + 0x5000, 4096)
            check(f'ep{ep}_write_data', p.rd(b + 0x84) == 1 and actual == data)
            alias = 3 << 39 | 0x10000000
            atu(p, ep, 0, alias, alias + 8191, host)
            b = start(p, ep, 1, alias, local, 16, direct=False)
            p.step(3)
            check(f'ep{ep}_outbound_success', p.rd(b + 0x84) == 1)
            p.wr(p.regs[ep] + 0x300004, 0)
            b = start(p, ep, 1, alias, local, 16, direct=False)
            p.step(3)
            check(f'ep{ep}_outbound_reject', p.rd(b + 0x84) == 4)
        # FLR changes EP epoch; the card's trace sequence must remain monotonic.
        p.flr(0)
        for off, value in ((0x10, p.regs[0]), (0x14, 0), (4, 6)):
            p.cfgwrite(0, off, value)
        p.rd(p.regs[0])
    finally:
        p.close()
    rows = events(work / 'qemu.log')
    if not enabled:
        check('default_no_transaction_logs', not rows)
        return dict(passed=True, checks=checks)
    check('transaction_logs_present', len(rows) > 20)
    check('sequence_monotonic', [e['request'] for e in rows] == list(range(1, len(rows) + 1)))
    for ep in (0, 1):
        selected = [e for e in rows if e['ep'] == ep]
        for bar in (0, 2):
            check(f'ep{ep}_BAR{bar}_logged', any(e.get('bar') == bar for e in selected))
        check(f'ep{ep}_BAR2_rejected_logged', any(e.get('bar') == 2 and e['result'] == 'rejected'
              for e in selected))
        dma = [e for e in selected if e.get('engine') == 'hdma']
        for write in (False, True):
            transfer = [e for e in dma if e['result'] == 'ok' and e['write'] == write
                        and e['address_domain'] == 'dma_bus_address']
            check(f'ep{ep}_chunks_{write}', [e['length'] for e in transfer] == [4093, 4096, 3])
            check(f'ep{ep}_data32_{write}', all(e['data32_valid'] == (e['length'] >= 4)
                  and (e['length'] < 4 or int(e['data32'], 16) == int.from_bytes(
                      bytes(((int(e['address'], 16) - (0x12000003 + ep * 0x10000 +
                            (0x4000 if write else 0)) + i) * 31 + ep) & 255 for i in range(4)),
                      'little')) for e in transfer))
        check(f'ep{ep}_ATU_exact_translation', any(e['result'] == 'ok' and e['noc_addr_valid']
              and int(e['address'], 16) == (3 << 39 | 0x10000000)
              and int(e['pci_addr'], 16) == 0x12000003 + ep * 0x10000 for e in dma))
        check(f'ep{ep}_ATU_failure_validity', any(e['result'] == 'rejected' and e['stage'] == 'outbound_atu'
              and e['noc_addr_valid'] and not e['pci_addr_valid'] and not e['data32_valid'] for e in dma))
    check('FLR_epoch_visible', len({e['ep_epoch'] for e in rows if e['ep'] == 0}) == 2)
    return dict(passed=True, checks=checks, events=len(rows))


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--qemu', type=Path, default=REPO / 'build/qemu-system-x86_64')
    args = ap.parse_args()
    work = HERE / 'evidence' / f'access-trace-{time.time_ns()}'
    work.mkdir()
    result = dict(passed=False, qemu_sha256=hashlib.sha256(args.qemu.read_bytes()).hexdigest(), cases={})
    try:
        for dies in (4, 8):
            for enabled in (False, True):
                key = f'{dies}die-{"on" if enabled else "off"}'
                folder = work / key
                folder.mkdir()
                result['cases'][key] = case(folder, args.qemu, enabled, dies)
                print(key, len(result['cases'][key]['checks']), 'checks PASS', flush=True)
        result['passed'] = True
    finally:
        (work / 'results.json').write_text(json.dumps(result, indent=2) + '\n')
        print('Evidence:', work, flush=True)


if __name__ == '__main__':
    main()
