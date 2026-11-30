#!/usr/bin/env python3
"""Linux-enumerated P6 dual-EP CP experiment with an isolated lab driver."""
import argparse
import gzip
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import time

from multicard_platform import Platform, HERE, REPO
from p6_layout import Layout, load_layout
from p6_cluster import BUILD, save, FORMAT_MAX_BYTES

KERNEL_SHA256 = '9d6eff6e7bcd5f5fba623f7a44c565ca6914da2b91110a8dc72a3a63cb088693'


def entry(name, data, mode, inode):
    name = name.encode() + b'\0'
    fields = [inode, mode, 0, 0, 1, 0, len(data), 0, 0, 0, 0, len(name), 0]
    header = b'070701' + b''.join(f'{value:08x}'.encode() for value in fields) + name
    return header + b'\0' * (-len(header) % 4) + data + b'\0' * (-len(data) % 4)


def busybox(archive):
    data = gzip.decompress(archive.read_bytes())
    offset = 0
    while data[offset:offset + 6] == b'070701':
        fields = [int(data[offset + 6 + i * 8:offset + 14 + i * 8], 16) for i in range(13)]
        size, namesize = fields[6], fields[11]
        name = data[offset + 110:offset + 110 + namesize - 1].decode()
        offset = (offset + 110 + namesize + 3) & ~3
        payload = data[offset:offset + size]
        offset = (offset + size + 3) & ~3
        if name == 'bin/busybox':
            return payload
    raise ValueError('pinned base initramfs has no busybox')


def prepare(work, args, *, app_source=None, extra_files=(), extra_sources=(), init_script=None,
            include_app=True):
    kernel = args.bundle / 'guest/vmlinuz-lts'
    if hashlib.sha256(kernel.read_bytes()).hexdigest() != KERNEL_SHA256:
        raise ValueError('Linux kernel differs from the pinned lab headers')
    manifest = json.loads((args.bundle / 'manifest.json').read_text())
    archive = args.bundle / 'guest/initramfs-8.cpio.gz'
    if hashlib.sha256(archive.read_bytes()).hexdigest() != manifest['files']['guest/initramfs-8.cpio.gz']:
        raise ValueError('base initramfs hash mismatch')
    module = work / 'module'
    module.mkdir()
    for name in ('p6_driver.c', 'p6_ioctl.h', 'p6_app.c'):
        shutil.copy2(HERE / 'linux' / name, module / name)
    if app_source:
        shutil.copy2(app_source, module / 'p6_app.c')
    for source in extra_sources:
        shutil.copy2(source, module / source.name)
    layout = args.address_layout
    names = dict(P6_WINDOW=layout.window_size, P6_DDR_OFFSET=layout.ddr_offset,
                 P6_INBOUND_OFFSET=layout.inbound_offset, P6_LOW_BASE=layout.low_base,
                 P6_LOW_STRIDE=layout.low_stride, P6_BAR_SIZE=layout.bar_size,
                 P6_CHIP0_EP=layout.chip0_ep, P6_CHIP1_EP=layout.chip1_ep)
    (module / 'p6_config.h').write_text('/* Generated from the validated P6 address layout. */\n' +
                                      ''.join(f'#define {key} 0x{value:x}ULL\n'
                                              for key, value in names.items()))
    save(work / 'layout.json', layout.describe())
    (module / 'Makefile').write_text('obj-m += p6_driver.o\n')
    commands = [['make', '-C', str(args.headers), 'M=' + str(module),
                 'CC=' + str(args.module_cc), 'modules']]
    if include_app:
        commands.append(['gcc', '-static', '-O2', '-Wall', '-Wextra', '-Werror', f'-DCARDS={args.cards}',
                         f'-DDIES={args.dies}', '-o', str(module / 'p6_app'), str(module / 'p6_app.c')])
    save(work / 'guest-build-commands.json', commands)
    with (work / 'guest-build.log').open('w') as log:
        for command in commands:
            subprocess.run(command, check=True, stdout=log, stderr=subprocess.STDOUT, timeout=180)
    init = b'''#!/bin/busybox sh
/bin/busybox mount -t proc proc /proc
/bin/busybox mount -t sysfs sysfs /sys
/bin/busybox mount -t devtmpfs devtmpfs /dev
if /bin/busybox insmod /p6_driver.ko; then
    /p6_app
    rc=$?
else
    rc=1
fi
echo P6_GUEST_EXIT=$rc
/bin/busybox poweroff -f
'''
    if args.interactive:
        init = b'''#!/bin/busybox sh
/bin/busybox mount -t proc proc /proc
/bin/busybox mount -t sysfs sysfs /sys
/bin/busybox mount -t devtmpfs devtmpfs /dev
export PATH=/bin
/bin/busybox insmod /p6_driver.ko || /bin/busybox poweroff -f
/p6_app init || /bin/busybox poweroff -f
exec /bin/busybox setsid /bin/busybox cttyhack /bin/busybox sh
'''
    if init_script is not None:
        init = init_script
    files = [('bin', b'', 0o40755), ('dev', b'', 0o40755), ('proc', b'', 0o40755),
             ('sys', b'', 0o40755), ('tmp', b'', 0o41777),
             ('bin/busybox', busybox(archive), 0o100755), ('init', init, 0o100755),
             ('p6_driver.ko', (module / 'p6_driver.ko').read_bytes(), 0o100644)]
    if include_app:
        files.append(('p6_app', (module / 'p6_app').read_bytes(), 0o100755))
    files.extend(extra_files)
    initrd = work / 'initramfs.cpio.gz'
    initrd.write_bytes(gzip.compress(b''.join(entry(name, data, mode, i)
                                            for i, (name, data, mode) in enumerate(files, 1)) +
                                    entry('TRAILER!!!', b'', 0, 999), mtime=0))
    save(work / 'guest-manifest.json', dict(kernel_sha256=KERNEL_SHA256,
         headers=str(args.headers), module_cc=str(args.module_cc),
         note='Local GCC compatibility wrapper; no production toolchain equivalence claim',
         files={str(p.relative_to(work)): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in [module / 'p6_driver.ko', initrd] +
                ([module / 'p6_app'] if include_app else [])}))
    return kernel, initrd


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--cards', type=int, choices=(2, 8))
    ap.add_argument('--dies', type=int, choices=(4, 8))
    ap.add_argument('--pcie-gen', type=int, choices=(4, 5))
    ap.add_argument('--layout', type=Path, help='same validated address profile as p6_cluster.py')
    ap.add_argument('--qemu', type=Path, default=REPO / 'build/qemu-system-x86_64')
    ap.add_argument('--spike', type=Path, default=BUILD / 'objects/spike')
    ap.add_argument('--system-config', type=Path, default=BUILD / 'source/riscv-isa-sim/smart/sm_system.cfg')
    ap.add_argument('--cc', type=Path, default=Path('/data/nuclei/gcc/bin/riscv64-unknown-elf-gcc'))
    ap.add_argument('--headers', type=Path, default=HERE.parent / 'p1/evidence/assets/headers/usr/src/linux-headers-6.12.114-0-lts')
    ap.add_argument('--module-cc', type=Path, default=HERE.parent / 'p1/evidence/host-module/gcc-compat')
    ap.add_argument('--bundle', type=Path, default=HERE.parent / 'simu/current')
    ap.add_argument('--task-max-bytes', type=lambda v: int(v, 0), default=0)
    ap.add_argument('--prepare-only', action='store_true')
    ap.add_argument('--interactive', action='store_true', help='keep Linux running with a Unix serial console')
    ap.add_argument('--iommu', action='store_true', help='enable VT-d and use Linux DMA IOVAs')
    ap.add_argument('--task-mailbox', action='store_true', help='use CP mailbox completion firmware')
    args = ap.parse_args()
    if not 0 <= args.task_max_bytes <= FORMAT_MAX_BYTES or args.task_max_bytes % 32:
        ap.error('--task-max-bytes must be 0 or 32..17179869152, aligned to 32')
    layout = load_layout(args.layout) if args.layout else Layout(
        cards=args.cards or 8, dies=args.dies or 8, pcie_gen=args.pcie_gen or 4)
    for field, value in (('cards', layout.cards), ('dies', layout.dies), ('pcie_gen', layout.pcie_gen)):
        if getattr(args, field) is not None and getattr(args, field) != value:
            ap.error('layout contradicts explicit topology/link arguments')
        setattr(args, field, value)
    args.address_layout = layout
    work = HERE / 'evidence' / f'linux-{args.cards}-{args.dies}-{time.time_ns()}'
    work.mkdir()
    result = dict(passed=False, cards=args.cards, dies=args.dies, pcie_gen=args.pcie_gen,
                  prepare_only=args.prepare_only, checks={},
                  task_max_bytes=args.task_max_bytes,
                  interactive=args.interactive,
                  iommu=args.iommu,
                  task_mailbox=args.task_mailbox,
                  qemu_sha256=hashlib.sha256(args.qemu.read_bytes()).hexdigest())
    p = None

    def check(name, ok):
        result['checks'][name] = bool(ok)
        if not ok:
            raise AssertionError(f'{name}: see {work / "linux.log"}')

    try:
        kernel, initrd = prepare(work, args)
        if args.prepare_only:
            result['passed'] = True
            return
        p = Platform(work, args, args.dies, args.cards, layout=layout,
                     chip0_ep=layout.chip0_ep,
                     guest=dict(kernel=kernel, initrd=initrd, serial=work / 'linux.log',
                                interactive=args.interactive, iommu=args.iommu))
        if args.interactive:
            save(work / 'console.json', dict(socket=str(p.console_path), pid=os.getpid(),
                                           qemu_pid=p.proc.pid, work=str(work)))
            print('Console:', p.console_path, flush=True)
            print('Logs:', work / 'linux.log', flush=True)
        code = p.proc.wait(timeout=None if args.interactive else 1200)
        text = (work / 'linux.log').read_text(errors='replace')
        check('qemu_exit', code == 0)
        check('no_kernel_panic', 'Kernel panic' not in text)
        if args.interactive:
            check('interactive_ready', f'P6_LINUX_READY cards={args.cards} dies={args.dies} ' in text)
            result['passed'] = True
            return
        check('guest_pass', f'P6_LINUX_PASS cards={args.cards} dies={args.dies} ' in text and
              'P6_GUEST_EXIT=0' in text and 'P6_FAIL' not in text)
        check('all_endpoints_identified', text.count('P6_ENDPOINT card=') == args.cards * 2)
        check('all_EP_MSI_X_received', text.count('P6_IRQ card=') == args.cards * 2)
        check('all_cards_completed', text.count('P6_CARD_PASS card=') == args.cards)
        if args.iommu:
            check('VT_d_enabled', 'DMAR: Intel(R) Virtualization Technology for Directed I/O' in text)
        for card in range(args.cards):
            events = [json.loads(line) for line in
                      (work / f'card{card}/service/events.jsonl').read_text().splitlines()]
            check(f'card{card}_one_model', sum(e['event'] == 'spawn' for e in events) == 1)
            logs = list((work / f'card{card}/service').glob('epoch-*/spike.log'))
            check(f'card{card}_real_NPU_CP', any('[Decode] DMA insn info:' in
                  path.read_text(errors='replace') for path in logs))
        result['passed'] = True
        print(f'Linux {args.cards} cards x {args.dies} die PASS', flush=True)
    finally:
        if p:
            p.close()
        save(work / 'results.json', result)
        print('Evidence:', work, flush=True)


if __name__ == '__main__':
    main()
