#!/usr/bin/env python3
"""Persistent local P6 QTest/Spike CP lab; not a Linux production runtime."""
import argparse
from dataclasses import asdict
import fcntl
import hashlib
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import time

from multicard_platform import Platform, HERE, REPO
from p6_layout import Layout, load_layout, unique, GLOBAL, NOC

DEFAULT_RUN = HERE / 'runs/current'
from model_paths import BUILD
MAX_REQUEST = 256 * 1024
FORMAT_MAX_BYTES = 0xfffffff8 * 4


def save(path, data):
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(data, indent=2) + '\n')
    temporary.replace(path)


def rpc(run, request, timeout=300):
    with socket.socket(socket.AF_UNIX) as conn:
        conn.settimeout(timeout)
        conn.connect(str(run / 'control.sock'))
        with conn.makefile('rwb', buffering=0) as stream:
            stream.write(json.dumps(request).encode() + b'\n')
            raw = stream.readline(MAX_REQUEST)
    reply = json.loads(raw)
    if not reply['ok']:
        raise RuntimeError(reply['error'])
    return reply['result']


class Lab:
    def __init__(self, platform, layout):
        self.p, self.layout = platform, layout
        self.task_id = 0

    def routes(self):
        digest = hashlib.sha256()
        valid = True
        count = 0
        for direction, entries in self.layout.entries().items():
            for item in entries:
                ep = item['card'] * 2 + item['ep']
                addr = (self.p.regs[ep] + 0x300000 + item['entry'] * 0x200 +
                        (0x100 if direction == 'inbound' else 0))
                actual = [self.p.rd(addr + off) for off in range(0, 36, 4)]
                expected = [0x2000, 0x80000000, item['base'] & 0xffffffff,
                            item['base'] >> 32, item['limit'] & 0xffffffff,
                            item['target'] & 0xffffffff, item['target'] >> 32,
                            0, item['limit'] >> 32]
                valid &= actual == expected
                for value in actual:
                    digest.update(value.to_bytes(4, 'little'))
                count += 1
        return dict(valid=valid, entries=count, register_sha256=digest.hexdigest())

    def status(self):
        p, layout = self.p, self.layout
        endpoints = []
        for ep, base in enumerate(p.regs):
            endpoints.append(dict(card=ep // 2, ep=ep % 2, bdf=f'0000:{ep+3:02x}:00.0',
                                  ready=bool(p.rd(base + 0x408)),
                                  task_max_bytes=p.read64reg(ep, 0x480) or p.rd(base + 0x47c),
                                  credit=p.rd(base + 0x444),
                                  session_state=p.rd(base + 0x24),
                                  card_epoch=p.rd(base + 0x1c),
                                  ep_epoch=p.rd(base + 0x20),
                                  p2p_bytes=p.read64reg(ep, 0x510),
                                  p2p_errors=p.read64reg(ep, 0x518),
                                  bar4=hex(p.peers[ep]), bar4_size=layout.bar_size))
        return dict(pid=os.getpid(), qemu_pid=p.proc.pid,
                    service_pids=[s.pid for s in p.services],
                    healthy=p.proc.poll() is None and all(s.poll() is None for s in p.services)
                            and all(e['ready'] for e in endpoints),
                    layout=asdict(layout), endpoints=endpoints)

    def cp(self, card, chip, source, dest, size, *, mask=None):
        p, layout = self.p, self.layout
        if p.proc.poll() is not None:
            raise RuntimeError('QEMU exited')
        if not size or size % 32 or size > self.task_limit(card, chip):
            raise ValueError('CP size is unaligned or exceeds the interface capability')
        self.task_id += 1
        exit_ep = layout.chip1_ep if chip else layout.chip0_ep
        submit = card * 2 + 1 - exit_ep
        base = p.regs[submit]
        if p.rd(base + 0x444) != 1:
            raise RuntimeError('submit EP has no credit')
        if mask is None:
            mask = sum(0x3c << (chip * 24 + die * 6) for die in range(4))
        sequence = p.rd(base + 0x478) + 1
        epoch = p.rd(base + 0x1c), p.rd(base + 0x20)
        for off, value in ((0x418, mask), (0x420, source), (0x428, dest), (0x438, 0)):
            p.reg64(submit, off, value)
        for off, value in ((0x410, self.task_id), (0x414, 2), (0x430, size // 4),
                           (0x434, 0), (0x40c, 0), (0x440, 1)):
            p.wr(base + off, value)
        error = p.rd(base + 0x40c)
        if error:
            raise RuntimeError(f'CP submission rejected: {error}')
        end = time.monotonic() + 125
        progress = 0
        while not p.rd(base + 0x44c):
            current = p.read64reg(submit, 0x488)
            if current != progress:
                progress = current
                end = time.monotonic() + 125
            if p.proc.poll() is not None or time.monotonic() > end:
                raise TimeoutError('CP completion timeout')
            time.sleep(.005)
        actual = (p.rd(base + 0x450), p.rd(base + 0x454), p.rd(base + 0x464),
                  p.rd(base + 0x458), p.rd(base + 0x45c), p.rd(base + 0x460))
        # Validate the task identity/status before consuming its completion.
        if actual != (self.task_id, 2, sequence, 0, *epoch):
            raise RuntimeError(f'CP completion mismatch: {actual}')
        p.wr(base + 0x470, sequence)
        if p.rd(base + 0x444) != 1:
            raise RuntimeError('CP ACK did not restore credit')

    def task_limit(self, card, chip):
        ep = card * 2 + 1 - (self.layout.chip1_ep if chip else self.layout.chip0_ep)
        limit = self.p.read64reg(ep, 0x480) or self.p.rd(self.p.regs[ep] + 0x47c)
        if not limit or limit % 32 or limit > FORMAT_MAX_BYTES:
            raise RuntimeError('invalid task size capability')
        return limit

    def copy(self, request):
        layout, p = self.layout, self.p
        card, peer = request['card'], request['peer']
        src_die, die = request.get('source_die', 0), request.get('die', 0)
        chip, ep = request.get('chip', 0), request.get('ep', 0)
        size, offset = request.get('size', 544), request.get('offset', 0)
        read = request.get('read', False)
        layout.endpoint(card, 0)
        layout.endpoint(peer, ep)
        layout.die(src_die)
        layout.die(die)
        if type(read) is not bool or type(size) is not int or type(offset) is not int:
            raise ValueError('read must be boolean; size/offset must be integers')
        if (size <= 0 or size % 32 or offset < 0 or offset % 32 or
                offset + size + 32 > layout.window_size):
            raise ValueError('copy must be 32-byte aligned and fit window with end guard')
        external = layout.external(chip, peer, ep, die, offset)
        local = layout.target(src_die, offset)
        remote = layout.target(die, offset)
        if card == peer:
            if read:
                raise ValueError('read is only used for cross-card pull')
            if src_die == die:
                raise ValueError('intracard copy requires different source/destination dies')
            external = remote
        source, dest = (external, local) if read else (local, external)
        source_ep, dest_ep = (peer * 2 + ep, card * 2) if read else (card * 2, peer * 2 + ep)
        source_addr, dest_addr = (remote, local) if read else (local, remote)
        # Initialization/readback use Host DMA; the payload copy uses real NPU CP.
        # Guard only the entire buffer so adjacent chunks cannot corrupt each other.
        digest = hashlib.sha256()
        exit_ep = card * 2 + (layout.chip1_ep if chip else layout.chip0_ep)
        sibling = card * 2 + 1 - exit_ep % 2
        before = p.read64reg(exit_ep, 0x510)
        sibling_before = p.read64reg(sibling, 0x510)
        start = time.monotonic()
        tasks = 0
        seed = self.task_id

        def payload(delta, length):
            identity = f'{card}:{peer}:{src_die}:{die}:{seed}:{delta}'.encode()
            return hashlib.shake_256(identity).digest(length)

        for address, value in ((source_addr - 32, b'\x37' * 32),
                               (source_addr + size, b'\x73' * 32)):
            p.local_write(source_ep, address, value)
        for address in (dest_addr - 32, dest_addr + size):
            p.local_write(dest_ep, address, b'\x59' * 32)
        for delta in range(0, size, 16384):
            length = min(16384, size - delta)
            p.local_write(source_ep, source_addr + delta, payload(delta, length))
            p.local_write(dest_ep, dest_addr + delta, b'\x59' * length)
        task_limit = self.task_limit(card, chip)
        for delta in range(0, size, task_limit):
            length = min(task_limit, size - delta)
            self.cp(card, chip, source + delta, dest + delta, length)
            tasks += 1
        for delta in range(0, size, 16384):
            length = min(16384, size - delta)
            values = payload(delta, length)
            for reader in (dest_ep, dest_ep ^ 1):
                if p.local_read(reader, dest_addr + delta, length) != values:
                    raise AssertionError('destination payload mismatch')
            if p.local_read(source_ep ^ 1, source_addr + delta, length) != values:
                raise AssertionError('source payload changed')
            digest.update(values)
        for reader in (dest_ep, dest_ep ^ 1):
            if (p.local_read(reader, dest_addr - 32, 32) != b'\x59' * 32 or
                    p.local_read(reader, dest_addr + size, 32) != b'\x59' * 32):
                raise AssertionError('destination guard changed')
        if (p.local_read(source_ep ^ 1, source_addr - 32, 32) != b'\x37' * 32 or
                p.local_read(source_ep ^ 1, source_addr + size, 32) != b'\x73' * 32):
            raise AssertionError('source guard changed')
        addresses = dict(cp_source=hex(source), cp_destination=hex(dest))
        if card != peer:
            expected_low = external & (GLOBAL - 1)
            pci = layout.bar(peer, ep) + layout.inbound_offset + die * layout.window_size + offset
            last = p.read64reg(exit_ep, 0x520)
            delta = last - external
            if not (0 <= delta < size and
                    p.read64reg(exit_ep, 0x528) == (NOC | expected_low) + delta and
                    p.read64reg(exit_ep, 0x530) == pci + delta and
                    p.read64reg(exit_ep, 0x538) == remote + delta and
                    p.read64reg(exit_ep, 0x510) - before == size and
                    p.read64reg(sibling, 0x510) == sibling_before):
                raise AssertionError('route domains/egress accounting mismatch')
            addresses.update(outbound_input=hex(NOC | expected_low),
                             pcie=hex(pci), inbound_output=hex(remote))
        elif p.read64reg(exit_ep, 0x510) != before or p.read64reg(sibling, 0x510) != sibling_before:
            raise AssertionError('intracard CP unexpectedly used PCIe')
        return dict(passed=True, card=card, peer=peer, chip=chip, source_die=src_die,
                    die=die, target_ep=ep, read=read, bytes=size, tasks=tasks,
                    task_max_bytes=task_limit,
                    payload_sha256=digest.hexdigest(), addresses=addresses,
                    seconds=round(time.monotonic() - start, 3))


def serve(args):
    run = args.run
    # A persistent exclusive lock prevents two owners of the same lab directory.
    with (run / 'owner.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        layout = load_layout(run / 'layout.json')
        stop = False

        def stopping(signum, frame):
            nonlocal stop
            stop = True

        signal.signal(signal.SIGTERM, stopping)
        signal.signal(signal.SIGINT, stopping)
        p = None
        control = run / 'control.sock'
        state = dict(state='starting', pid=os.getpid(), started=time.time(), layout=asdict(layout))
        save(run / 'state.json', state)
        try:
            work = run / f'session-{time.time_ns()}'
            work.mkdir()
            p = Platform(work, args, layout.dies, layout.cards, layout.chip0_ep, layout=layout)
            p.install_layout(layout)
            lab = Lab(p, layout)
            save(run / 'addresses.json', layout.describe())
            state.update(state='running', work=str(work), qemu_pid=p.proc.pid,
                         service_pids=[s.pid for s in p.services])
            with socket.socket(socket.AF_UNIX) as listener:
                control.unlink(missing_ok=True)
                listener.bind(str(control))
                os.chmod(control, 0o600)
                listener.listen(8)
                listener.settimeout(.5)
                save(run / 'state.json', state)
                while not stop:
                    if p.proc.poll() is not None or any(s.poll() is not None for s in p.services):
                        raise RuntimeError('QEMU or model supervisor exited; see session logs')
                    try:
                        conn, _ = listener.accept()
                    except socket.timeout:
                        continue
                    with conn:
                        conn.settimeout(10)
                        with conn.makefile('rwb', buffering=0) as stream:
                            try:
                                raw = stream.readline(MAX_REQUEST + 1)
                                if len(raw) > MAX_REQUEST or not raw.endswith(b'\n'):
                                    raise ValueError('invalid or oversized command')
                                request = json.loads(raw, object_pairs_hook=unique)
                                command = request['command']
                                if command == 'status':
                                    result = lab.status()
                                elif command == 'routes':
                                    result = lab.routes()
                                elif command == 'copy':
                                    result = lab.copy(request)
                                    with (work / 'copies.jsonl').open('a') as output:
                                        output.write(json.dumps(result) + '\n')
                                elif command == 'stop':
                                    stop, result = True, dict(stopping=True)
                                else:
                                    raise ValueError('unknown command')
                                reply = dict(ok=True, result=result)
                            except (ValueError, KeyError, TypeError, RuntimeError,
                                    AssertionError, TimeoutError, OSError) as exc:
                                reply = dict(ok=False, error=str(exc))
                            try:
                                stream.write(json.dumps(reply).encode() + b'\n')
                            except OSError:
                                pass  # A disconnected client must not tear down the lab.
            state['state'] = 'stopped'
        except BaseException as exc:
            state.update(state='failed', error=str(exc))
            raise
        finally:
            if p:
                p.close()
            state['ended'] = time.time()
            save(run / 'state.json', state)
            control.unlink(missing_ok=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--run', type=Path, default=DEFAULT_RUN)
    sub = ap.add_subparsers(dest='command', required=True)
    start = sub.add_parser('start')
    start.add_argument('--layout', type=Path, default=HERE / 'profiles/8cards-fixed.json')
    for parser in (start, sub.add_parser('_serve')):
        parser.add_argument('--qemu', type=Path, default=REPO / 'build/qemu-system-x86_64')
        parser.add_argument('--spike', type=Path, default=BUILD / 'objects/spike')
        parser.add_argument('--system-config', type=Path, default=BUILD / 'source/riscv-isa-sim/smart/sm_system.cfg')
        parser.add_argument('--task-max-bytes', type=lambda v: int(v, 0), default=0,
                            help='optional quota in bytes; 0 uses the task format capability')
        parser.add_argument('--task-mailbox', action='store_true', help='use CP mailbox completion firmware')
        parser.add_argument('--cc', type=Path, default=Path('/data/nuclei/gcc/bin/riscv64-unknown-elf-gcc'))
    sub.add_parser('status')
    sub.add_parser('stop')
    sub.add_parser('map')
    sub.add_parser('routes', help='verify actual installed ATU registers')
    cp = sub.add_parser('copy', help='initialize, execute CP, verify both EP readbacks and guards')
    cp.add_argument('--card', type=int, default=0, help='CP issuer card')
    cp.add_argument('--peer', type=int, default=1)
    cp.add_argument('--chip', type=int, default=0, help='CP issuer chip')
    cp.add_argument('--source-die', type=int, default=0, help='issuer-card buffer die, linear 0..7')
    cp.add_argument('--die', type=int, default=7, help='peer buffer die, linear 0..7')
    cp.add_argument('--ep', type=int, choices=(0, 1), default=0, help='target EP')
    cp.add_argument('--size', type=lambda v: int(v, 0), default=544)
    cp.add_argument('--offset', type=lambda v: int(v, 0), default=0)
    cp.add_argument('--read', action='store_true', help='pull data from peer')
    args = ap.parse_args()
    args.run = args.run.resolve()
    if len(str(args.run / 'control.sock').encode()) > 107:
        ap.error('run path is too long for a Unix socket')
    if args.command == '_serve':
        args.pcie_gen = load_layout(args.run / 'layout.json').pcie_gen
        serve(args)
        return
    if args.command == 'start':
        if not 0 <= args.task_max_bytes <= FORMAT_MAX_BYTES or args.task_max_bytes % 32:
            ap.error('--task-max-bytes must be 0 or 32..17179869152, aligned to 32')
        layout = load_layout(args.layout)
        args.run.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Serialize launch/config writes, including the interval before _serve locks.
        with (args.run / 'launch.lock').open('a') as launch_lock:
            fcntl.flock(launch_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with (args.run / 'owner.lock').open('a') as owner:
                fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
                save(args.run / 'layout.json', asdict(layout))
            command = [sys.executable, str(Path(__file__).resolve()), '--run', str(args.run), '_serve']
            for key in ('qemu', 'spike', 'system_config', 'cc'):
                command.extend(['--' + key.replace('_', '-'), str(getattr(args, key).resolve())])
            command += ['--task-max-bytes', str(args.task_max_bytes)]
            if args.task_mailbox:
                command += ['--task-mailbox']
            with (args.run / 'supervisor.log').open('a') as log:
                process = subprocess.Popen(command, stdin=subprocess.DEVNULL,
                                           stdout=log, stderr=subprocess.STDOUT,
                                           start_new_session=True)
            end = time.monotonic() + 120
            while True:
                if process.poll() is not None:
                    raise RuntimeError(f'lab failed to start: {args.run / "supervisor.log"}')
                try:
                    result = rpc(args.run, dict(command='status'), timeout=2)
                    if result['pid'] == process.pid:
                        break
                except (OSError, ValueError, RuntimeError):
                    pass
                if time.monotonic() > end:
                    process.terminate()
                    raise TimeoutError('lab startup timeout; see supervisor.log')
                time.sleep(.1)
    elif args.command == 'map':
        result = load_layout(args.run / 'layout.json').describe()
    elif args.command == 'routes':
        result = rpc(args.run, dict(command='routes'))
    elif args.command == 'status':
        try:
            result = rpc(args.run, dict(command='status'))
        except OSError:
            result = json.loads((args.run / 'state.json').read_text())
            result['healthy'] = False
    elif args.command == 'stop':
        result = rpc(args.run, dict(command='stop'))
        end = time.monotonic() + 60
        while (args.run / 'control.sock').exists():
            if time.monotonic() > end:
                raise TimeoutError('lab teardown timeout; see supervisor.log')
            time.sleep(.1)
        result = json.loads((args.run / 'state.json').read_text())
    else:
        request = {k: v for k, v in vars(args).items() if k != 'run'}
        result = rpc(args.run, request, timeout=max(300, args.size // 16384 * 35 + 60))
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, RuntimeError, TimeoutError) as error:
        sys.exit(str(error))
