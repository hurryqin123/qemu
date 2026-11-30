#!/usr/bin/env python3
"""Real QEMU P6 memory/DMA/requester/reset checks; no Spike/model claim."""
import argparse
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
sys.path.insert(0, str(REPO / 'zc_simulator/tools/p6'))
from config import load, DDR1_BASE, DDR1_SIZE


class QTest:
    def __init__(self, work, qemu, config, *, second_card=False, memory_export=None,
                 session_socket=None, session_timeout_ms=10000, qmp=False,
                 task_queue=False, task_timeout_ms=10000, access_trace=False):
        self.temp = tempfile.TemporaryDirectory(prefix='zc-p6-')
        self.path = Path(self.temp.name) / 'qt.sock'
        self.qmp_path = Path(self.temp.name) / 'qmp.sock'
        self.proc = self.conn = self.stream = None
        args = config.qemu_devices(test_memory_only=True)
        if access_trace:
            args[1] += ",access-trace=on"
        if memory_export:
            args[1] += f',memory-export-socket={memory_export}'
        if session_socket:
            args[1] += (f',session-socket={session_socket},'
                        f'session-timeout-ms={session_timeout_ms}')
        if task_queue:
            args[1] += f',task-queue=on,task-timeout-ms={task_timeout_ms}'
        # Stable devfns for requester/IOMMU checks, without enumerating firmware.
        args[3] += ',addr=2'
        args[5] += ',addr=3'
        if second_card:
            other = replace(config, card_id=1).qemu_devices(test_memory_only=True)
            if access_trace:
                other[1] += ',access-trace=on'
            other[3] += ',addr=4'
            other[5] += ',addr=5'
            args += other
        self.command = [str(qemu), '-L', str(REPO / 'pc-bios'), '-machine', 'q35',
                        '-m', '512M', '-accel', 'qtest', '-display', 'none',
                        '-nodefaults', '-device', 'intel-iommu,caching-mode=on',
                        '-qtest', f'unix:{self.path},server=on,wait=off',
                        '-qtest-log', '/dev/null'] + args
        if qmp:
            self.command += ['-qmp', f'unix:{self.qmp_path},server=on,wait=off']
        (work / 'command.json').write_text(json.dumps(self.command, indent=2))
        with (work / 'qemu.log').open('w') as log:
            self.proc = subprocess.Popen(self.command, stdout=log, stderr=subprocess.STDOUT)
        try:
            self.conn = socket.socket(socket.AF_UNIX)
            self.conn.settimeout(10)
            end = time.monotonic() + 10
            while True:
                try:
                    self.conn.connect(str(self.path))
                    break
                except (FileNotFoundError, ConnectionRefusedError):
                    if self.proc.poll() is not None or time.monotonic() > end:
                        raise RuntimeError(f'QEMU start failed: {work / "qemu.log"}')
                    time.sleep(.01)
            self.stream = self.conn.makefile('rwb', buffering=0)
            self.regs, self.windows = [], []
            for i in range(4 if second_card else 2):
                reg, window = 0xc0000000 + i * 0x4000000, 0xc2000000 + i * 0x4000000
                for off, value in [(0x10, reg), (0x14, 0), (0x18, window),
                                   (0x1c, 0), (4, 6)]:
                    self.cfgwrite(i, off, value)
                self.regs.append(reg)
                self.windows.append(window)
        except BaseException:
            self.close()
            raise

    def raw(self, command):
        self.stream.write(command.encode() + b'\n')
        result = self.stream.readline().decode().split()
        if not result or result[0] != 'OK':
            raise RuntimeError(f'qtest {command}: {result}')
        return result[1] if len(result) > 1 else '0'

    def q(self, command):
        return int(self.raw(command), 0)

    def rd(self, address):
        return self.q(f'readl {address:#x}')

    def wr(self, address, value):
        self.q(f'writel {address:#x} {value:#x}')

    def wq(self, address, value):
        self.q(f'writeq {address:#x} {value:#x}')

    def write(self, address, data):
        self.q(f'write {address:#x} {len(data):#x} 0x{data.hex()}')

    def read(self, address, length):
        return bytes.fromhex(self.raw(f'read {address:#x} {length:#x}').removeprefix('0x'))

    def cfgwrite(self, ep, off, value):
        self.q(f'outl 0xcf8 {0x80000000 | ((ep + 2) << 11) | off:#x}')
        self.q(f'outl 0xcfc {value:#x}')

    def cfgread(self, ep, off):
        self.q(f'outl 0xcf8 {0x80000000 | ((ep + 2) << 11) | off:#x}')
        return self.q('inl 0xcfc')

    def reg64(self, ep, off, value):
        self.wr(self.regs[ep] + off, value & 0xffffffff)
        self.wr(self.regs[ep] + off + 4, value >> 32)

    def window(self, ep, address):
        self.wr(self.regs[ep] + 0x48, 0)
        self.reg64(ep, 0x40, address)
        self.wr(self.regs[ep] + 0x48, 1)

    def submit(self, ep, local, host, length, command, request=7):
        self.reg64(ep, 0x100, local)
        self.reg64(ep, 0x108, host)
        self.wr(self.regs[ep] + 0x110, length)
        self.wr(self.regs[ep] + 0x118, request)
        self.wr(self.regs[ep] + 0x114, command)

    def step(self, count=1):
        for _ in range(count):
            self.q('clock_step 1000000')

    def flr(self, ep):
        self.cfgwrite(ep, 0x88, self.cfgread(ep, 0x88) | (1 << 15))

    def msix(self, ep):
        cap = self.cfgread(ep, 0x34) & 0xff
        while cap:
            header = self.cfgread(ep, cap)
            if header & 0xff == 0x11:
                return cap
            cap = (header >> 8) & 0xff
        raise RuntimeError('MSI-X capability missing')

    def close(self):
        if self.stream:
            self.stream.close()
        if self.conn:
            self.conn.close()
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        self.temp.cleanup()

    def system_reset(self):
        with socket.socket(socket.AF_UNIX) as conn:
            conn.settimeout(5)
            conn.connect(str(self.qmp_path))
            with conn.makefile('rwb', buffering=0) as stream:
                json.loads(stream.readline())
                for command in ('qmp_capabilities', 'system_reset'):
                    stream.write(json.dumps({'execute': command}).encode() + b'\n')
                    while True:
                        reply = json.loads(stream.readline())
                        if 'error' in reply:
                            raise RuntimeError(reply)
                        if 'return' in reply:
                            break


def exercise(work, qemu, config, check):
    p = QTest(work, qemu, config, second_card=True)
    try:
        for ep in range(2):
            base = p.regs[ep]
            check(f'ep{ep}_identity', p.rd(base) == 0x5a435036 and
                  p.rd(base + 0x14) == ep and p.rd(base + 0x18) == config.die_count)
            check(f'ep{ep}_model_not_ready', p.rd(base + 8) == 1)
            check(f'ep{ep}_gen_x8_cap', p.cfgread(ep, 0x8c) & 0x3ff ==
                  (8 << 4) | config.pcie_gen)
            check(f'ep{ep}_gen_x8_status', (p.cfgread(ep, 0x90) >> 16) & 0x3ff ==
                  (8 << 4) | config.pcie_gen)
        regions = config.regions()
        for i, region in enumerate(regions):
            for ep in range(2):
                p.window(ep, region['base'])
            p.wr(p.windows[0], 0xa5000000 | i)
            check(f'region{i}_ep0_write_ep1_read', p.rd(p.windows[1]) == 0xa5000000 | i)
            p.wr(p.windows[1] + 4, 0xb6000000 | i)
            check(f'region{i}_ep1_write_ep0_read', p.rd(p.windows[0] + 4) == 0xb6000000 | i)
        # Same local offsets on every die must be different backing pages.
        for i, region in enumerate(regions):
            p.window(0, region['base'])
            check(f'region{i}_no_alias', p.rd(p.windows[0]) == 0xa5000000 | i)
        for ep in (0, 1):
            for i, region in enumerate(regions):
                p.window(ep, region['base'] + region['size'] - 4)
                p.wr(p.windows[ep], 0xdead1234)
                check(f'ep{ep}_region{i}_last_word', p.rd(p.windows[ep]) == 0xdead1234)
                check(f'ep{ep}_region{i}_end_rejected', p.rd(p.windows[ep] + 4) == 0xffffffff)
            for i, invalid in enumerate([DDR1_BASE, 0x8000000000, 0x018000000000,
                                         (config.chip_num << 42) | 0xc000000000,
                                         0x10c000000000, 0xfffffffffffffffc]):
                p.window(ep, invalid)
                check(f'ep{ep}_invalid{i}', p.rd(p.windows[ep] + 4) == 0xffffffff and
                      p.rd(p.regs[ep] + 0xc) == 1)
        # The old P2 external window contains die1 DDR1. P6 decodes it as global.
        address = config.global_address(0, 1, DDR1_BASE)
        p.window(0, address)
        check('die1_global_no_external_conflict', p.rd(p.windows[0]) == 0xa5000002)
        p.window(2, regions[1]['base'])
        check('physical_cards_isolated', p.rd(p.windows[2]) == 0)
        p.wr(p.windows[2], 0x12345678)
        p.window(0, regions[1]['base'])
        check('second_card_cannot_overwrite_first', p.rd(p.windows[0]) == 0xa5000001)
        # Keep independent windows active, including across Unit boundary on 8 die.
        p.window(0, regions[1]['base'])
        p.window(1, regions[-1]['base'])
        check('independent_ep_windows', p.rd(p.windows[0]) == 0xa5000001 and
              p.rd(p.windows[1]) == 0xa5000000 | (len(regions) - 1))
        for ep in (0, 1):
            table = p.regs[ep] + 0x2000
            p.wr(table, 0x15000000 + ep * 4)
            p.wr(table + 4, 0)
            p.wr(table + 8, 0x12340000 + ep)
            p.wr(table + 12, 1)
            cap = p.msix(ep)
            p.cfgwrite(ep, cap, p.cfgread(ep, cap) | (1 << 31))
        for ep in (0, 1):
            host = 0x12000003 + ep * 0x10000
            data = bytes((i * 31 + ep) & 255 for i in range(8193))
            p.write(host, data)
            local = regions[ep + 1]['base'] + 0x1000
            p.submit(ep, local, host, len(data), 1)
            p.step(5)
            check(f'ep{ep}_host_to_card', p.rd(p.regs[ep] + 0x11c) == 2 and
                  p.rd(p.regs[ep] + 0x120) == len(data))
            p.submit(ep, local, host + 0x8000, len(data), 2)
            p.step(5)
            check(f'ep{ep}_card_to_host_bytes', p.read(host + 0x8000, len(data)) == data)
        check('both_masked_completions_pending', all(p.rd(b + 0x3000) & 1 for b in p.regs[:2]))
        p.wr(p.regs[0] + 0x200c, 0)
        check('ep0_unmask_delivers_own_irq', p.rd(0x15000000) == 0x12340000 and
              p.rd(p.regs[0] + 0x3000) & 1 == 0)
        check('ep0_unmask_preserves_ep1_pending', p.rd(0x15000004) == 0 and
              p.rd(p.regs[1] + 0x3000) & 1 == 1)
        # Same request_id on both EPs, actual concurrent DMA, masked MSI-X pending.
        for ep in (0, 1):
            p.submit(ep, regions[-1]['base'] + 0x10000 + ep * 0x10000,
                     0x12000000 + ep * 0x10000, 16384, 1, request=99)
        p.step(1)
        check('both_ep_requests_in_flight', all(p.rd(b + 0x11c) == 1 for b in p.regs[:2]))
        epoch = p.rd(p.regs[1] + 0x20)
        card_epoch = p.rd(p.regs[1] + 0x1c)
        p.flr(0)
        p.step(6)
        check('flr_preserves_sibling_dma', p.rd(p.regs[1] + 0x11c) == 2 and
              p.rd(p.regs[1] + 0x118) == 99 and p.rd(p.regs[1] + 0x120) == 16384)
        check('flr_scoped_epochs', p.rd(p.regs[1] + 0x20) == epoch and
              p.rd(p.regs[1] + 0x1c) == card_epoch)
        # PCI core resets BARs and Memory Enable during FLR. Restore enumeration
        # before inspecting the reset function, otherwise zero could be no decode.
        for off, value in [(0x10, p.regs[0]), (0x14, 0),
                           (0x18, p.windows[0]), (0x1c, 0), (4, 6)]:
            p.cfgwrite(0, off, value)
        check('flr_function_decodes_again', p.rd(p.regs[0]) == 0x5a435036)
        check('flr_cancels_own_request', p.rd(p.regs[0] + 0x11c) == 0 and
              p.rd(p.regs[0] + 0x48) == 0)
        # Refuse Host DMA with bus mastering off; no Host bytes change.
        p.cfgwrite(0, 4, 2)
        p.write(0x13000000, bytes(16))
        p.submit(0, regions[1]['base'], 0x13000000, 16, 2)
        p.step(1)
        check('bus_master_disabled', p.rd(p.regs[0] + 0x11c) == 3 and
              p.read(0x13000000, 16) == bytes(16))
        p.cfgwrite(0, 4, 6)
        # Two devfns, same IOVA, different VT-d context/domain and GPA.
        root, ctx, iova = 0x10000000, 0x10010000, 0x800000
        p.wq(root, ctx | 1)
        for ep in (0, 1):
            l4 = 0x10080000 + ep * 0x10000
            l3, l2, l1 = l4 + 0x1000, l4 + 0x2000, l4 + 0x3000
            p.wq(ctx + ((ep + 2) << 3) * 16, l4 | 1)
            p.wq(ctx + ((ep + 2) << 3) * 16 + 8, ((ep + 1) << 8) | 2)
            p.wq(l4, l3 | 3)
            p.wq(l3, l2 | 3)
            p.wq(l2 + 4 * 8, l1 | 3)
            p.wq(l1, (0x14000000 + ep * 0x10000) | 3)
            p.write(0x14000000 + ep * 0x10000, bytes([0x61 + ep]) * 64)
        p.wq(0xfed90020, root)
        p.wr(0xfed90018, 1 << 30)
        p.wr(0xfed90018, 1 << 31)
        check('vtd_enabled', bool(p.rd(0xfed9001c) & (1 << 31)))
        for ep in (0, 1):
            local = regions[-1]['base'] + 0x30000 + ep * 0x10000
            p.submit(ep, local, iova, 64, 1)
        p.step(2)
        for ep in (0, 1):
            p.window(1 - ep, regions[-1]['base'] + 0x30000 + ep * 0x10000)
            check(f'ep{ep}_own_iommu_domain', p.rd(p.regs[ep] + 0x11c) == 2 and
                  p.rd(p.windows[1 - ep]) == int.from_bytes(bytes([0x61 + ep]) * 4, 'little'))
            p.submit(ep, regions[-1]['base'] + 0x30000 + ep * 0x10000,
                     iova + 0x100, 64, 2)
        p.step(2)
        for ep in (0, 1):
            check(f'ep{ep}_iommu_write_domain', p.rd(p.regs[ep] + 0x11c) == 2 and
                  p.read(0x14000100 + ep * 0x10000, 64) == bytes([0x61 + ep]) * 64)
        p.submit(0, regions[1]['base'], iova + 4096, 64, 2)
        p.step(1)
        check('iommu_unmapped_page_fails', p.rd(p.regs[0] + 0x11c) == 3 and
              p.rd(p.regs[0] + 0x120) == 0)
        p.submit(0, regions[1]['base'] + 0x50000, iova, 8192, 1)
        p.step(3)
        check('partial_dma_reports_actual_progress', p.rd(p.regs[0] + 0x11c) == 3 and
              p.rd(p.regs[0] + 0x120) == 4096)
        p.submit(1, regions[-1]['base'] + DDR1_SIZE - 4, iova, 8, 1)
        check('cross_region_dma_rejected', p.rd(p.regs[1] + 0x11c) == 3)
    finally:
        p.close()


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--qemu', type=Path, default=REPO / 'build/qemu-system-x86_64')
    args = ap.parse_args()
    work = HERE / 'evidence' / f'memory-{time.time_ns()}'
    work.mkdir(parents=True)
    result = dict(passed=False, scope='qemu-memory-dma-only', model_tested=False,
                  qemu_sha256=hashlib.sha256(args.qemu.read_bytes()).hexdigest(), cases={})
    try:
        for dies in (4, 8):
            for gen in (4, 5):
                name = f'{dies}die-gen{gen}'
                case = work / name
                case.mkdir()
                checks = result['cases'][name] = {}
                config = replace(load(HERE / f'profiles/{dies}die-dual-ep.json'), pcie_gen=gen)
                def check(key, condition):
                    checks[key] = bool(condition)
                    if not condition:
                        raise AssertionError(f'{name}/{key}')
                exercise(case, args.qemu.resolve(), config, check)
                print(f'{name}: {len(checks)} checks PASS', flush=True)
        result['passed'] = True
    finally:
        (work / 'results.json').write_text(json.dumps(result, indent=2) + '\n')
        print('Evidence:', work, flush=True)


if __name__ == '__main__':
    main()
