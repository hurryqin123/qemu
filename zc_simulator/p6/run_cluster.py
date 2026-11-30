#!/usr/bin/env python3
"""End-to-end persistent lab/fixed-window/large BAR/lifecycle validation."""
import argparse
from dataclasses import asdict, replace
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

from p6_cluster import HERE, REPO, Layout, rpc, save


def alive(pid):
    try:
        return Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()[0] != 'Z'
    except FileNotFoundError:
        return False


def exercise(folder, layout, *, matrix=True, large=False, faults=False):
    run = folder / 'lab'
    profile = folder / 'layout.json'
    save(profile, asdict(layout))
    command = [sys.executable, str(HERE / 'p6_cluster.py'), '--run', str(run)]
    checks, copies = {}, []
    started = False

    def check(key, value):
        checks[key] = bool(value)
        if not value:
            raise AssertionError(key)

    def cli(*args, ok=True):
        process = subprocess.run(command + list(args), capture_output=True, text=True, timeout=150)
        if (process.returncode == 0) != ok:
            raise RuntimeError(process.stdout + process.stderr)
        return json.loads(process.stdout) if ok else process.stderr

    def copy(**request):
        result = rpc(run, dict(command='copy', **request), timeout=600)
        copies.append(result)
        check(f'copy{len(copies)}', result['passed'])
        return result

    def descendants(status):
        state = json.loads((run / 'state.json').read_text())
        work = Path(state['work'])
        spike = []
        for path in work.glob('card*/service/events.jsonl'):
            for line in path.read_text().splitlines():
                event = json.loads(line)
                if event['event'] == 'spawn':
                    spike.append(event['pid'])
        return [status['qemu_pid'], *status['service_pids'], *spike]

    def await_dead(pids):
        end = time.monotonic() + 15
        while any(alive(pid) for pid in pids) and time.monotonic() < end:
            time.sleep(.1)
        return not any(alive(pid) for pid in pids)

    try:
        status = cli('start', '--layout', str(profile))
        started = True
        check('ready_all_endpoints', status['healthy'] and len(status['endpoints']) == layout.cards * 2)
        original = (run / 'layout.json').read_bytes()
        check('duplicate_start_rejected', bool(cli('start', '--layout', str(profile), ok=False)))
        check('duplicate_start_preserves_configuration', (run / 'layout.json').read_bytes() == original)
        map_hash = hashlib.sha256((run / 'addresses.json').read_bytes()).hexdigest()
        routes_before = rpc(run, dict(command='routes'))
        check('initial_ATU_registers_match_plan', routes_before['valid'])
        for card in range(layout.cards):
            for peer in range(layout.cards):
                if card == peer:
                    continue
                for chip in range(layout.dies // 4):
                    for ep in (0, 1):
                        for die in range(layout.dies if matrix else 1):
                            for read in (False, True):
                                copy(card=card, peer=peer, chip=chip, ep=ep, die=die,
                                     source_die=(die + chip * 4 + 1) % layout.dies,
                                     size=(32, 544)[(die + ep) % 2], read=read)
            print(f'  card{card} fixed routes PASS', flush=True)
        # Every directed source/destination die pair in card0, no PCIe traffic.
        for source_die in range(layout.dies):
            for die in range(layout.dies):
                if source_die != die:
                    copy(card=0, peer=0, chip=source_die // 4,
                         source_die=source_die, die=die, size=32)
        if large:
            for read in (False, True):
                result = copy(card=0, peer=layout.cards - 1, chip=layout.dies // 4 - 1,
                              source_die=layout.dies - 1, die=layout.dies - 1,
                              ep=int(read), size=(1 << 20) + 544, read=read)
                check(f'large_{read}_segmented', result['tasks'] == 1)
            result = copy(card=0, peer=1, die=layout.dies - 1,
                          offset=layout.window_size - 576, size=544)
            check('window_last_payload_and_end_guard', result['passed'])
        for request in (dict(size=33), dict(card=layout.cards), dict(chip=layout.dies // 4),
                        dict(die=layout.dies), dict(offset=layout.window_size - 32, size=32),
                        dict(card=0, peer=0, source_die=0, die=0)):
            try:
                rpc(run, dict(command='copy', **(dict(card=0, peer=1) | request)))
            except RuntimeError:
                pass
            else:
                raise AssertionError(f'invalid copy accepted: {request}')
        check('invalid_requests_keep_environment_healthy', rpc(run, dict(command='status'))['healthy'])
        check('map_unchanged_during_all_tasks',
              hashlib.sha256((run / 'addresses.json').read_bytes()).hexdigest() == map_hash)
        check('actual_ATU_registers_unchanged', rpc(run, dict(command='routes')) == routes_before)
        status = rpc(run, dict(command='status'))
        check('all_credits_recovered', all(e['credit'] == 1 for e in status['endpoints']))
        check('no_route_errors', all(e['p2p_errors'] == 0 for e in status['endpoints']))
        pids = descendants(status)
        check('eight_models_or_configured_count', len(pids) == 1 + layout.cards * 2)
        if faults:
            os.kill(status['pid'], signal.SIGKILL)
            check('supervisor_SIGKILL_reaps_QEMU_services_models', await_dead(pids))
            status = cli('start', '--layout', str(profile))
            check('restart_after_SIGKILL_healthy', status['healthy'])
            copy(card=0, peer=1, die=layout.dies - 1, size=544)
            pids = descendants(status)
            os.kill(status['qemu_pid'], signal.SIGKILL)
            check('QEMU_failure_cleans_services_models', await_dead(pids))
            end = time.monotonic() + 15
            while json.loads((run / 'state.json').read_text())['state'] != 'failed':
                if time.monotonic() > end:
                    raise TimeoutError('failed state not published')
                time.sleep(.1)
            status = cli('start', '--layout', str(profile))
            copy(card=0, peer=1, die=layout.dies - 1, size=544)
            pids = descendants(status)
        state = cli('stop')
        started = False
        check('normal_stop_state', state['state'] == 'stopped')
        check('normal_stop_reaps_children', await_dead(pids))
        return dict(passed=True, layout=asdict(layout), checks=checks, copies=copies,
                    address_map_sha256=map_hash)
    finally:
        if started:
            try:
                cli('stop')
            except (OSError, RuntimeError, subprocess.TimeoutExpired):
                pass
        save(folder / 'partial.json', dict(checks=checks, copies=copies))


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--case', choices=('all', '8cards', '4die', '64g', '2t'), default='all')
    args = ap.parse_args()
    # Unix socket paths must stay short; evidence lives in the repository.
    folder = HERE / 'evidence' / f'cluster-{time.time_ns()}'
    folder.mkdir()
    result = dict(passed=False, cases={}, qemu_sha256=hashlib.sha256(
        (REPO / 'build/qemu-system-x86_64').read_bytes()).hexdigest())
    cases = [('8cards', Layout(), True, True, True),
             ('4die', Layout(cards=2, dies=4, pcie_gen=5, chip0_ep=1), True, False, False),
             ('64g', Layout(cards=2, bar_size=1 << 36, inbound_offset=(1 << 35) + 0x100000),
              True, False, False),
             ('2t', Layout(cards=2, bar_size=1 << 41, bar_base=1 << 41,
                           inbound_offset=(1 << 40) + 0x100000), False, False, False)]
    try:
        for name, layout, matrix, large, faults in cases:
            if args.case not in ('all', name):
                continue
            work = folder / name
            work.mkdir()
            result['cases'][name] = exercise(work, layout, matrix=matrix, large=large, faults=faults)
            print(name, len(result['cases'][name]['copies']), 'copies PASS', flush=True)
        result['passed'] = True
    finally:
        save(folder / 'results.json', result)
        print('Evidence:', folder, flush=True)


if __name__ == '__main__':
    main()
