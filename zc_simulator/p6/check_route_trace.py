#!/usr/bin/env python3
"""Validate cross-card logs against independent firmware job/data expectations."""
import argparse
from collections import defaultdict
import hashlib
import json
from pathlib import Path

from run_access_trace import events
from run_memory import HERE, REPO


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--crosscard', type=Path, required=True)
    ap.add_argument('--failures', type=Path, required=True)
    ap.add_argument('--output', type=Path, required=True)
    args = ap.parse_args()
    args.crosscard = args.crosscard.resolve()
    args.failures = args.failures.resolve()
    checks = {}
    result = dict(passed=False, checks=checks, inputs={})

    def check(name, ok):
        checks[name] = bool(ok)
        if not ok:
            raise AssertionError(name)

    try:
        for path in (args.crosscard, args.failures):
            for name in ('results.json', 'qemu.log'):
                f = path / name
                result['inputs'][str(f.relative_to(REPO))] = hashlib.sha256(f.read_bytes()).hexdigest()
            check(path.name + '_functional_pass', json.loads((path / 'results.json').read_text())['passed'])
        rows = events(args.crosscard / 'qemu.log')
        cp = [e for e in rows if e.get('engine') == 'npu_proxy']
        jobs = json.loads((args.crosscard / 'results.json').read_text())['jobs']
        for j in jobs:
            key = f"c{j['source_card']}d{j['source_die']}_to_c{j['target_card']}d{j['target_die']}_b{j['bank']}_s{j['sequence']}"
            addr = int(j['destination_syspa'], 16)
            matched = []
            for e in cp:
                delta = int(e['address'], 16) - addr
                if (e['card'] == j['source_card'] and 0 <= delta < 544 and e['write'] and
                    e['data32_valid'] and int(e['data32'], 16) == (j['sequence'] ^ (delta // 4))):
                    matched.append((delta, e))
            check(key + '_all_data_chunks', sorted(delta for delta, e in matched) == list(range(0, 544, 32)))
            peer_ep = j['source_die'] // 4
            bus = 0x1000000000 + (j['target_card'] * 2 + peer_ep) * (1 << 35)
            bus += 0x100000 + j['target_die'] * 0x20000
            target = (j['target_die'] << 40) | (1 << 39) | (0x4000000000 + 0xa00000)
            check(key + '_address_chain', all(e['result'] == 'ok' and e['length'] == 32 and
                  e['ep'] == peer_ep and e['peer_card'] == j['target_card'] and e['peer_ep'] == peer_ep and
                  e['noc_addr_valid'] and int(e['noc_addr'], 16) == (3 << 39 | ((addr + delta) & ((1 << 39) - 1))) and
                  e['pci_addr_valid'] and int(e['pci_addr'], 16) == bus + delta and
                  e['target_syspa_valid'] and int(e['target_syspa'], 16) == target + delta
                  for delta, e in matched))
            for label, source, address in [('notify', j['source_card'], int(j['notify_syspa'], 16)),
                                           ('ack', j['target_card'], int(j['ack_syspa'], 16))]:
                check(key + '_' + label, any(e['card'] == source and int(e['address'], 16) == address and
                      e['result'] == 'ok' and e['write'] and e['length'] == 4 and e['data32_valid'] and
                      int(e['data32'], 16) == j['sequence'] for e in cp))
        check('both_requesters_hdma_peer', all(any(e.get('engine') == 'hdma' and e['ep'] == ep and
              e['write'] == write and e['peer_card'] == 1 and e['result'] == 'ok' and
              e['target_syspa_valid'] for e in rows) for ep in (0, 1) for write in (False, True)))
        bar = [e for e in rows if e.get('bar') == 4]
        check('BAR4_mailbox_write_data', any(e['operation'] == 'write' and e['value'] == '0x00000006' and
              e['result'] == 'ok' and e['device_addr_valid'] and
              int(e['device_addr'], 16) == (7 << 40 | 1 << 39 | 0x18019004) for e in bar))
        check('firmware_DBI_ATU_HDMA_logged', all(any(e['event'] == 'p6_dbi' and
              low <= (int(e['address'], 16) & ((1 << 39) - 1)) < high for e in rows)
              for low, high in ((0x21300000, 0x21304000), (0x21380000, 0x21381000))))
        failed = events(args.failures / 'qemu.log')
        cp_fail = [e for e in failed if e.get('engine') == 'npu_proxy' and e['result'] == 'rejected']
        for stage, pci_valid, target_valid in [('outbound_atu', False, False), ('source_bme', False, False),
                                              ('inbound_atu', True, False), ('destination_ready_memory', True, False)]:
            selected = [e for e in cp_fail if e['stage'] == stage]
            check(stage + '_failure_stage', bool(selected) and all(e['noc_addr_valid'] and
                  e['pci_addr_valid'] == pci_valid and e['target_syspa_valid'] == target_valid for e in selected))
        # Each card has an independent sequence, preserved across session resets.
        for label, selected in [('crosscard', rows), ('faults', failed)]:
            by_card = defaultdict(list)
            for e in selected:
                by_card[e['card']].append(e['request'])
            check(label + '_sequence_no_duplicates_or_gaps', all(values == list(range(1, len(values) + 1))
                  for values in by_card.values()))
        check('session_reset_epochs_visible', len({e['epoch'] for e in failed if e['card'] == 0}) == 7)
        result.update(passed=True, verified_jobs=len(jobs), crosscard_events=len(rows), failure_events=len(failed))
    finally:
        args.output.write_text(json.dumps(result, indent=2) + '\n')
    print(len(checks), 'trace checks PASS:', args.output)


if __name__ == '__main__':
    main()
