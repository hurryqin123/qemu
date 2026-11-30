#!/usr/bin/env python3
"""One-card experimental Spike supervisor for DDR/dispatcher probes."""
import argparse
import array
import hashlib
import json
import os
from pathlib import Path
import select
import signal
import socket
import struct
import subprocess
import sys
import time

from config import load
from memory_export import MemoryExport
from boot_config import BootConfig

READY, EXIT, ERROR, PONG, PING = range(1, 6)
CONTROL = struct.Struct('<8s6I')
stopping = False


def stop_signal(*_):
    global stopping
    stopping = True


class Service:
    def __init__(self, args):
        self.args = args
        self.config = load(args.profile)
        self.boot = BootConfig(args.boot_config, self.config.die_count) if args.boot_config else None
        self.child = None
        self.last_epoch = 0
        self.client_identity = None
        self.connection = 0
        self.work = args.work.resolve()
        self.work.mkdir(parents=True, exist_ok=False)
        files = [args.profile.resolve(), args.spike.resolve(),
                 args.system_config.resolve(), args.firmware.resolve(),
                 Path(__file__).resolve(), Path(__file__).with_name('exec_model.py'),
                 Path(__file__).with_name('boot_config.py'),
                 Path(__file__).with_name('memory_export.py')]
        manifest = dict(scope='experimental-DDR-supervisor',
                        boot_config_sha256=self.boot.hashes if self.boot else None,
                        dispatch_v2=args.dispatch_v2,
                        ready_mode=args.ready_mode,
                        ready_address=args.ready_address, ready_value=args.ready_value,
                        start_timeout=args.start_timeout,
                        sha256={str(p): hashlib.sha256(p.read_bytes()).hexdigest()
                                for p in files})
        (self.work / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n')
        self.events = (self.work / 'events.jsonl').open('a', buffering=1)

    def event(self, name, **detail):
        self.events.write(json.dumps(dict(time_ns=time.time_ns(), event=name,
                                         card=self.config.card_id,
                                         epoch=self.last_epoch, **detail)) + '\n')

    def reply(self, memory, kind, sequence=0, detail=0):
        packet = CONTROL.pack(b'ZCP6CTL1', kind, self.config.card_id,
                              memory.epoch, sequence, detail & 0xffffffff, 0)
        if memory.peer.send(packet) != len(packet):
            raise RuntimeError('short control send')

    def read32(self, memory, address):
        for region, fd in zip(memory.regions, memory.fds):
            offset = address - region['base']
            if 0 <= offset <= region['size'] - 4:
                return int.from_bytes(os.pread(fd, 4, offset), 'little')
        raise ValueError('firmware readiness address is outside shared DDR')

    def reap(self):
        if self.child:
            pid = self.child.pid
            if self.child.poll() is None:
                self.child.terminate()
                try:
                    self.child.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    self.child.kill()
            code = self.child.wait(timeout=5)
            self.event('reaped', pid=pid, exit_code=code)
            self.child = None

    def serve_epoch(self, memory):
        pid, uid, _ = struct.unpack('3i', memory.peer.getsockopt(
            socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('3i')))
        # Epochs belong to a QEMU process. A new terminal B starts at epoch 1.
        # Include process birth time so PID reuse cannot inherit another VM.
        birth = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()[19]
        identity = (pid, uid, birth)
        if identity != self.client_identity:
            self.client_identity = identity
            self.last_epoch = 0
            self.connection += 1
            self.event('client_connected', pid=pid, connection=self.connection)
        if memory.epoch <= self.last_epoch:
            raise ValueError('non-increasing card epoch')
        self.last_epoch = memory.epoch
        self.event('memory_received', regions=len(memory.fds))
        pending = self.work / 'reload-config.json'
        replacement = None
        if pending.exists():
            replacement = json.loads(pending.read_text())
            boot = BootConfig(Path(replacement['cfg']), self.config.die_count)
            if boot.hashes != replacement['hashes']:
                raise ValueError('replacement inputs changed after staging')
        else:
            boot = self.boot
        if boot:
            boot.load(memory)
            self.event('boot_images_loaded', programs=len(boot.programs))
        if replacement:
            self.boot = boot
            applied = self.work / 'applied-config.json'
            tmp = applied.with_suffix('.tmp')
            tmp.write_text(json.dumps(replacement, indent=2) + '\n')
            tmp.replace(applied)
            pending.unlink()
            self.event('replacement_applied', request=replacement['request'])
        command = [str(self.args.spike.resolve()), '--runtime-func',
                   '--cfg-file=' + str(self.args.system_config.resolve()),
                   *self.config.spike_topology_args(), *memory.spike_args(),
                   *(['--p6-dispatch-v2'] if self.args.dispatch_v2 else []),
                   *(['--p6-pcie-proxy'] if self.args.pcie_proxy else []),
                   str(self.args.firmware.resolve())]
        folder = self.work / f'epoch-{memory.epoch}'
        if self.connection > 1:
            folder = self.work / f'connection-{self.connection}' / folder.name
            folder.parent.mkdir(exist_ok=True)
        folder.mkdir()
        (folder / 'command.json').write_text(json.dumps(command, indent=2) + '\n')
        with (folder / 'spike.log').open('w') as log:
            self.child = subprocess.Popen(
                [sys.executable, str(Path(__file__).with_name('exec_model.py')),
                 str(os.getpid()), *command], cwd=folder, pass_fds=memory.fds,
                stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                start_new_session=True)
            self.event('spawn', pid=self.child.pid)
            ready = False
            deadline = time.monotonic() + self.args.start_timeout
            memory.peer.settimeout(.1)
            while not stopping:
                if select.select([memory.peer], [], [], .01)[0]:
                    packet, ancillary, flags, _ = memory.peer.recvmsg(
                        CONTROL.size, socket.CMSG_SPACE(16 * 4), socket.MSG_CMSG_CLOEXEC)
                    # QEMU sends no descriptors after the initial setup packet.
                    for level, kind, data in ancillary:
                        if level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS:
                            fds = array.array('i')
                            fds.frombytes(data[:len(data) - len(data) % fds.itemsize])
                            for fd in fds:
                                os.close(fd)
                    if not packet:
                        self.event('disconnect')
                        return
                    if (ancillary or flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC) or
                            len(packet) != CONTROL.size):
                        raise ValueError('invalid QEMU control packet')
                    magic, kind, card, epoch, sequence, detail, reserved = CONTROL.unpack(packet)
                    if (magic != b'ZCP6CTL1' or kind != PING or
                            card != self.config.card_id or epoch != memory.epoch or
                            not sequence or detail or reserved):
                        raise ValueError('invalid QEMU heartbeat identity')
                    self.reply(memory, PONG, sequence)
                code = self.child.poll()
                if self.args.ready_mode == 'transport':
                    # Host owns firmware/IPC readiness. The proxy marker only
                    # confirms model memory/device construction, not MCU boot.
                    observed_ready = code is None and (not self.args.pcie_proxy or
                        self.read32(memory, 0x2030000c) == 0x50365058)
                else:
                    observed_ready = self.read32(memory, self.args.ready_address) == self.args.ready_value
                if not ready and observed_ready:
                    self.reply(memory, READY)
                    ready = True
                    self.event('transport_ready' if self.args.ready_mode == 'transport' else
                               'firmware_ready', pid=self.child.pid)
                if code is not None:
                    if code == 0 and self.boot:
                        self.boot.export(memory)
                        self.event('boot_outputs_exported', outputs=len(self.boot.outputs))
                    self.reply(memory, EXIT if ready and code == 0 else ERROR,
                               detail=code if code else (0 if ready else 1))
                    self.event('exit', pid=self.child.pid, exit_code=code, ready=ready)
                    return
                if not ready and time.monotonic() >= deadline:
                    self.reply(memory, ERROR, detail=2)
                    self.event('startup_timeout', pid=self.child.pid)
                    return

    def run(self):
        try:
            with MemoryExport(self.args.socket) as memory:
                memory.listener.settimeout(.2)
                self.event('listen', path=str(memory.path))
                while not stopping:
                    try:
                        memory.receive(self.config, session=True)
                        self.serve_epoch(memory)
                    except socket.timeout:
                        if memory.peer:
                            self.event('peer_timeout')
                    except (OSError, ValueError, RuntimeError) as exc:
                        self.event('error', reason=str(exc))
                    finally:
                        # Do not accept the next session until the old writer is dead.
                        self.reap()
                        memory.release()
        finally:
            self.reap()
            self.events.close()


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    for name in ('profile', 'socket', 'spike', 'system-config', 'firmware', 'work'):
        ap.add_argument('--' + name, type=Path, required=True)
    ap.add_argument('--ready-address', type=lambda x: int(x, 0), default=0x20010008)
    ap.add_argument('--ready-mode', choices=('memory', 'transport'), default='memory',
                    help='transport: do not require a firmware-private ready word')
    ap.add_argument('--boot-config', type=Path,
                    help='P5-style BIN config for the P6 software loader (DDR only)')
    ap.add_argument('--ready-value', type=lambda x: int(x, 0), default=0x50365032)
    ap.add_argument('--start-timeout', type=float, default=10)
    ap.add_argument('--dispatch-v2', action='store_true',
                    help='Explicitly enable the P6 dispatcher ABI in the child model')
    ap.add_argument('--pcie-proxy', action='store_true',
                    help='Enable the experimental SYS_PA PCIe proxy')
    args = ap.parse_args()
    if args.start_timeout <= 0:
        ap.error('--start-timeout must be positive')
    if args.pcie_proxy and not args.dispatch_v2:
        ap.error('--pcie-proxy requires --dispatch-v2')
    if args.boot_config and not args.dispatch_v2:
        ap.error('--boot-config requires --dispatch-v2 and the P6 boot monitor ELF')
    signal.signal(signal.SIGTERM, stop_signal)
    signal.signal(signal.SIGINT, stop_signal)
    Service(args).run()


if __name__ == '__main__':
    main()
