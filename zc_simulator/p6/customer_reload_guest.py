"""Guest half of P6 per-card reload. Invoked over SSH as root."""
import contextlib
import json
import mmap
import os
from pathlib import Path
import struct
import sys
import time


def rd(regs, offset):
    return struct.unpack_from('<I', regs, offset)[0]


def main():
    spec = json.loads(sys.argv[1])
    devices = []
    with contextlib.ExitStack() as stack:
        for dev in sorted(Path('/sys/bus/pci/devices').iterdir()):
            if (dev / 'vendor').read_text().strip() != '0x16c3' or \
                    (dev / 'device').read_text().strip() != '0xabce':
                continue
            f = stack.enter_context((dev / 'resource0').open('r+b', buffering=0))
            # Include the original HDMA channel bank in the quiet-state check.
            regs = stack.enter_context(mmap.mmap(f.fileno(), 0x381000))
            if rd(regs, 0) != 0x5a435036:
                raise RuntimeError('P6 identity mismatch')
            devices.append((dev, regs, rd(regs, 0x10), rd(regs, 0x14)))
        selected = [(d, r) for d, r, c, e in devices if c == spec['card']]
        if len(selected) != 2:
            raise RuntimeError('target card must have both P6 endpoints')
        if spec['action'] == 'preflight':
            # Peers may DMA into this card, so all Host clients must be quiet.
            for proc in Path('/proc').glob('[0-9]*'):
                if proc.name == str(os.getpid()):
                    continue
                try:
                    maps = (proc / 'maps').read_text()
                    links = [str(p.readlink()) for p in (proc / 'fd').iterdir()]
                except (FileNotFoundError, ProcessLookupError):
                    continue
                if '/dev/p6_c' in maps or '/resource' in maps and '/sys/' in maps or any(
                    '/dev/p6_c' in x or '/sys/' in x and '/resource' in x for x in links):
                    raise RuntimeError(f'card client still open in PID {proc.name}; stop all card clients')
            for dev, regs, _, _ in devices:
                if rd(regs, 0x11c) == 1 or rd(regs, 0x474) or any(
                        rd(regs, 0x380080 + ch * 0x100) == 1 for ch in range(16)):
                    raise RuntimeError('DMA/task active on ' + dev.name)
            print(json.dumps(dict(endpoints=[d.name for d, _ in selected], quiet=True)))
        elif spec['action'] == 'reset':
            # Whole-card reset reaps one model and resets both EPs, including
            # MSI-X. Rebind the lab driver to restore its vectors afterwards.
            epoch = rd(selected[0][1], 0x1c)
            struct.pack_into('<I', selected[0][1], 0x28, 1)
            if rd(selected[0][1], 0x1c) != epoch + 1:
                raise RuntimeError('card reset did not advance epoch')
            driver = Path('/sys/bus/pci/drivers/p6-lab')
            for dev, _ in selected:
                (driver / 'unbind').write_text(dev.name)
                (driver / 'bind').write_text(dev.name)
            print(json.dumps(dict(epoch=epoch + 1, endpoints=[d.name for d, _ in selected])))
        elif spec['action'] == 'wait':
            end = time.monotonic() + spec['timeout']
            while not all(rd(r, 8) & 1 for _, r in selected):
                if any(rd(r, 0x24) == 4 for _, r in selected):
                    raise RuntimeError('replacement model failed')
                if time.monotonic() >= end:
                    raise TimeoutError('replacement transport timeout')
                time.sleep(.05)
            print(json.dumps(dict(transport_ready=True, epoch=rd(selected[0][1], 0x1c),
                                  endpoints=[d.name for d, _ in selected],
                                  firmware_readiness_checked=False,
                                  atu_reconfiguration_required=True)))
        else:
            raise ValueError('unknown reload action')


if __name__ == '__main__':
    main()
