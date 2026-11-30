"""P6 switch-local multi-card QTest platform; one model service per card."""
from dataclasses import replace
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time

from run_memory import QTest, REPO, HERE
from config import load
from run_host_tasks import compile_probe

PEER_BASE, PEER_SIZE = 0x1000000000, 1 << 35


class Platform(QTest):
    def __init__(self, work, args, dies, count=2, chip0_ep=0, *, layout=None, guest=None,
                 firmware=None, ready_address=0x20010008, ready_value=0x50365032,
                 boot_config=None, ready_mode='memory', backends=None):
        if backends is not None:
            if firmware or boot_config or len(backends) != count:
                raise ValueError('external backends must match cards and own their firmware/config')
            if any(not Path(b['socket']).is_socket() for b in backends):
                raise ValueError('start the P6 Spike backends before QEMU')
        if boot_config and firmware is None:
            raise ValueError('boot_config requires the explicit P6 boot monitor firmware')
        if guest and not layout:
            raise ValueError('Linux platform requires an explicit layout')
        if layout and (layout.dies != dies or layout.cards != count or
                       layout.pcie_gen != args.pcie_gen):
            raise ValueError('layout and platform topology must agree')
        self.temp = tempfile.TemporaryDirectory(prefix='p6-multi-')
        self.path = Path(self.temp.name) / 'qt.sock'
        self.qmp_path = Path(self.temp.name) / 'qmp.sock'
        self.proc = self.conn = self.stream = None
        self.services = []
        self.work, self.count, self.dies = work, count, dies
        self.cfg = load(HERE / f'profiles/{dies}die-dual-ep.json')
        self.cfg = replace(self.cfg, pcie_gen=args.pcie_gen)
        self.regs = [0x80000000 + i * 0x4000000 for i in range(count * 2)]
        self.windows = [v + 0x2000000 for v in self.regs]
        self.peer_size = layout.bar_size if layout else PEER_SIZE
        peer_base = layout.bar_base if layout else PEER_BASE
        self.peers = [peer_base + i * self.peer_size for i in range(count * 2)]
        custom_firmware = firmware is not None or backends is not None
        elf = firmware if custom_firmware else compile_probe(work, args.cc, dies,
                            task_mailbox=getattr(args, 'task_mailbox', False))
        device_args = ['-device', 'pcie-root-port,id=rp,addr=2,chassis=1',
                       '-device', 'x3130-upstream,id=sw,bus=rp']
        try:
            for card in range(count):
                folder = work / f'card{card}'
                folder.mkdir()
                profile = folder / 'profile.json'
                cfg = replace(self.cfg, card_id=card)
                from dataclasses import asdict
                profile.write_text(json.dumps(asdict(cfg), indent=2) + '\n')
                path = (Path(backends[card]['socket']) if backends is not None else
                        Path(self.temp.name) / f'c{card}.sock')
                command = [sys.executable, str(REPO / 'zc_simulator/tools/p6/session_service.py'),
                           '--profile', str(profile), '--socket', str(path),
                           '--work', str(folder / 'service'), '--spike', str(args.spike),
                           '--system-config', str(args.system_config), '--firmware', str(elf),
                           '--dispatch-v2', '--pcie-proxy',
                           '--ready-mode', ready_mode,
                           '--ready-address', hex(ready_address), '--ready-value', hex(ready_value)]
                if boot_config:
                    command += ['--boot-config', str(boot_config)]
                if backends is None:
                    (folder / 'service-command.json').write_text(json.dumps(command, indent=2))
                    with (folder / 'service.log').open('w') as log:
                        launch = command
                        if layout:
                            launch = [sys.executable, str(REPO / 'zc_simulator/tools/p6/exec_model.py'),
                                      str(os.getpid())] + command
                        service = subprocess.Popen(launch, stdout=log, stderr=subprocess.STDOUT)
                    self.services.append(service)
                    end = time.monotonic() + 15
                    while not path.exists():
                        if service.poll() is not None or time.monotonic() > end:
                            raise RuntimeError('service start failed')
                        time.sleep(.01)
                devices = cfg.qemu_devices(test_memory_only=True)
                devices[1] += (f',session-socket={path},task-queue={"off" if custom_firmware else "on"},pcie-p2p=on,'
                               f'task-timeout-ms=120000,chip0-ep={chip0_ep}')
                devices[1] += f',task-max-bytes={getattr(args, "task_max_bytes", 0)}'
                if getattr(args, "access_trace", False):
                    devices[1] += ",access-trace=on"
                if custom_firmware:
                    devices[1] += ',firmware-pcie=on'
                if layout:
                    devices[1] += f',chip1-ep={layout.chip1_ep}'
                device_args += devices[:2]
                for ep in range(2):
                    index = card * 2 + ep
                    endpoint = devices[3 + ep * 2] + f',bus=ds{index},addr=0'
                    if layout:
                        endpoint += f',peer-bar-size={layout.bar_size}'
                    if guest and count == 8:
                        # 16 default 32-MiB non-prefetchable windows make the
                        # firmware round the bridge window up to an unplaceable
                        # 1 GiB. A 16-MiB aperture keeps that window at 512 MiB.
                        endpoint += ',window-bar-size=16M'
                    device_args += ['-device', f'xio3130-downstream,id=ds{index},'
                                    f'bus=sw,addr={index + 1:x},chassis={index + 2}',
                                    '-device', endpoint]
            hole_size = (self.peers[-1] + self.peer_size + (1 << 30)
                         if layout else 768 << 30)
            self.command = [str(args.qemu), '-L', str(REPO / 'pc-bios'), '-machine', 'q35',
                            '-m', guest.get('memory', '512M') if guest else '512M',
                            '-accel', 'tcg' if guest else 'qtest',
                            '-display', 'none', '-nodefaults',
                            '-global', f'q35-pcihost.pci-hole64-size={hole_size}',
                            '-qtest', f'unix:{self.path},server=on,wait=off',
                            '-qtest-log', '/dev/null',
                            '-qmp', f'unix:{self.qmp_path},server=on,wait=off'] + device_args
            if layout and hole_size >= 1 << 40:
                # The default qtest CPU exposes only 40 physical address bits.
                self.command += ['-cpu', 'max,phys-bits=46']
            if guest:
                append = 'console=ttyS0 rdinit=/init pci=realloc=on panic=-1'
                if guest.get('iommu'):
                    self.command += ['-device', 'intel-iommu,intremap=on,caching-mode=on']
                    append += ' intel_iommu=on iommu.strict=1'
                if guest.get('disk'):
                    state = Path(guest['state'])
                    self.command += ['-smp', '4,sockets=1,cores=4,threads=1',
                        '-boot', 'order=c',
                        '-drive', f'file={guest["disk"]},format=qcow2,if=none,id=osdisk',
                        '-device', 'virtio-blk-pci,drive=osdisk,addr=4,iommu_platform=on,disable-legacy=on',
                        '-drive', f'file={state}/seed.iso,format=raw,media=cdrom,readonly=on',
                        '-netdev', f'user,id=net0,hostfwd=tcp:{guest["bind"]}:{guest["ssh_port"]}-:22,hostfwd=tcp:{guest["bind"]}:{guest["rdp_port"]}-:3389',
                        '-device', 'virtio-net-pci,netdev=net0,addr=5,romfile=,iommu_platform=on,disable-legacy=on',
                        '-fsdev', f'local,id=share,path={state}/share,security_model=none',
                        '-device', 'virtio-9p-pci,fsdev=share,mount_tag=hostshare,addr=6,iommu_platform=on,disable-legacy=on']
                else:
                    self.command += ['-kernel', str(guest['kernel']), '-initrd', str(guest['initrd']),
                                     '-append', append]
                self.command += ['-monitor', 'none', '-no-reboot',
                                 '-chardev', f'file,id=p6bios,path={work / "firmware.log"}',
                                 '-device', 'isa-debugcon,iobase=0x402,chardev=p6bios']
                if guest.get('interactive'):
                    self.console_path = Path(self.temp.name) / 'console.sock'
                    self.command += ['-chardev', f'socket,id=p6console,path={self.console_path},'
                                     f'server=on,wait=off,logfile={guest["serial"]}',
                                     '-serial', 'chardev:p6console']
                else:
                    self.command += ['-serial', f'file:{guest["serial"]}']
            (work / 'command.json').write_text(json.dumps(self.command, indent=2))
            with (work / 'qemu.log').open('w') as log:
                launch = self.command
                if layout:
                    launch = [sys.executable, str(REPO / 'zc_simulator/tools/p6/exec_model.py'),
                              str(os.getpid())] + launch
                self.proc = subprocess.Popen(launch, stdout=log, stderr=subprocess.STDOUT)
            if guest:
                # Linux owns enumeration and ATU setup through the P6 driver.
                return
            self.conn = socket.socket(socket.AF_UNIX)
            self.conn.settimeout(10)
            end = time.monotonic() + 15
            while True:
                try:
                    self.conn.connect(str(self.path))
                    break
                except (FileNotFoundError, ConnectionRefusedError):
                    if self.proc.poll() is not None or time.monotonic() > end:
                        raise RuntimeError('QEMU start failed')
                    time.sleep(.01)
            self.stream = self.conn.makefile('rwb', buffering=0)
            for b, d, primary, secondary in ((0, 16, 0, 1), (1, 0, 1, 2)):
                self.bridge(b, d, primary, secondary, count * 2 + 2,
                            self.regs[0], self.regs[-1] + 0x3ffffff,
                            peer_base, self.peers[-1] + self.peer_size - 1)
            for i in range(count * 2):
                self.bridge(2, (i + 1) * 8, 2, i + 3, i + 3,
                            self.regs[i], self.regs[i] + 0x3ffffff,
                            self.peers[i], self.peers[i] + self.peer_size - 1)
                self.restore(i)
            if custom_firmware:
                end = time.monotonic() + 30
                while not all(self.rd(b + 8) & 1 for b in self.regs):
                    if self.proc.poll() is not None or time.monotonic() > end:
                        raise RuntimeError('custom firmware session not ready')
                    time.sleep(.01)
            else:
                self.wait_ready()
        except BaseException:
            self.close()
            raise

    def config(self, bus, devfn, off, value):
        self.q(f'outl 0xcf8 {0x80000000 | bus << 16 | devfn << 8 | off:#x}')
        self.q(f'outl 0xcfc {value:#x}')

    def bridge(self, b, d, primary, secondary, sub, low, high, pref, end):
        for off, value in ((0x18, primary | secondary << 8 | sub << 16),
                           (0x20, (low >> 16) & 0xfff0 | high & 0xfff00000),
                           (0x24, (pref >> 16) & 0xfff0 | 1 | end & 0xfff00000 | 0x10000),
                           (0x28, pref >> 32), (0x2c, end >> 32), (4, 6)):
            self.config(b, d, off, value)

    def cfgwrite(self, ep, off, value):
        self.config(ep + 3, 0, off, value)

    def cfgread(self, ep, off):
        self.q(f'outl 0xcf8 {0x80000000 | (ep + 3) << 16 | off:#x}')
        return self.q('inl 0xcfc')

    def restore(self, ep):
        for off, value in ((0x10, self.regs[ep]), (0x14, 0),
                           (0x18, self.windows[ep]), (0x1c, 0),
                           (0x20, self.peers[ep] & 0xffffffff),
                           (0x24, self.peers[ep] >> 32), (4, 6)):
            self.cfgwrite(ep, off, value)

    def wait_ready(self):
        end = time.monotonic() + 30
        while not all(self.rd(b + 0x408) for b in self.regs):
            if self.proc.poll() is not None or time.monotonic() > end:
                raise RuntimeError('model firmware not ready')
            time.sleep(.01)

    def atu(self, ep, index, base, limit, target, inbound=False, enabled=True):
        addr = self.regs[ep] + 0x300000 + index * 0x200 + (0x100 if inbound else 0)
        for off, value in ((4, 0), (0, 0x2000), (8, base & 0xffffffff),
                           (12, base >> 32), (16, limit & 0xffffffff),
                           (20, target & 0xffffffff), (24, target >> 32),
                           (28, 0), (32, limit >> 32),
                           (4, 0x80000000 if enabled else 0)):
            self.wr(addr + off, value)

    def install_layout(self, layout):
        """Install once before tasks; never mutate routes during CP execution."""
        for direction, entries in layout.entries().items():
            for item in entries:
                self.atu(item['card'] * 2 + item['ep'], item['entry'],
                         item['base'], item['limit'], item['target'],
                         inbound=direction == 'inbound')

    def read64reg(self, ep, off):
        while True:
            high = self.rd(self.regs[ep] + off + 4)
            low = self.rd(self.regs[ep] + off)
            if high == self.rd(self.regs[ep] + off + 4):
                return low | high << 32

    def local_write(self, ep, address, data):
        host = 0x10000000 + ep * 0x10000
        self.write(host, data)
        self.submit(ep, address, host, len(data), 1)
        self.step((len(data) + 4095) // 4096 + 2)
        if self.rd(self.regs[ep] + 0x11c) != 2:
            raise RuntimeError('Host initialization DMA failed')

    def local_read(self, ep, address, size):
        host = 0x11000000 + ep * 0x10000
        self.submit(ep, address, host, size, 2)
        self.step((size + 4095) // 4096 + 2)
        if self.rd(self.regs[ep] + 0x11c) != 2:
            raise RuntimeError('Host verification DMA failed')
        return self.read(host, size)

    def close(self):
        super().close()
        for service in self.services:
            if service.poll() is None:
                service.terminate()
                try:
                    service.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    service.kill()
                    service.wait(timeout=5)
