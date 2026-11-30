#!/usr/bin/env python3
"""Independent MCU/NPU BIN download test; NOT P5 ABI compatibility acceptance."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import time

from multicard_platform import HERE, REPO, Platform
from p6_cluster import BUILD, save
from p6_layout import Layout
from run_linux import prepare


def build_images(work, cc):
    src = HERE / 'customer'
    flags = [str(cc), '-O2', '-g', '-Wall', '-Wextra', '-Werror',
             '-march=rv64imac_zicsr_zifencei', '-mabi=lp64', '-mcmodel=medany',
             '-msmall-data-limit=0', '-ffreestanding', '-fno-builtin',
             '-fno-stack-protector', '-nostdlib', '-nostartfiles',
             '-Wl,--no-relax', '-Wl,--build-id=none']
    commands = [flags + ['-Wl,-T,' + str(src / 'monitor.ld'),
                '-o', str(work / 'monitor.elf'), str(src / 'monitor.S'), str(src / 'monitor.c')]]
    for build in (1, 2):
        for role, base in [('mcu', 0x4001000000), ('npu', 0x4001100000)]:
            name = role + ('-reload' if build == 2 else '')
            commands.append(flags + ['-DIMAGE_IS_MCU=' + str(int(role == 'mcu')),
                f'-DIMAGE_BUILD_ID={build}',
                '-Wl,-T,' + str(src / 'image.ld'), '-Wl,--defsym=IMAGE_BASE=' + hex(base),
                '-o', str(work / f'{name}.elf'), str(src / 'image.S'), str(src / 'image.c'),
                str(HERE / 'runtime/dma_cp.S')])
            commands.append([str(cc).removesuffix('gcc') + 'objcopy', '-O', 'binary',
                             str(work / f'{name}.elf'), str(work / f'{name}.bin')])
    save(work / 'image-build-commands.json', commands)
    with (work / 'image-build.log').open('w') as log:
        for command in commands:
            subprocess.run(command, check=True, stdout=log, stderr=subprocess.STDOUT, timeout=60)
    return work / 'monitor.elf'


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--cards', type=int, choices=(2, 8), default=2)
    ap.add_argument('--dies', type=int, choices=(4, 8), default=8)
    ap.add_argument('--pcie-gen', type=int, choices=(4, 5), default=4)
    ap.add_argument('--iommu', action='store_true')
    ap.add_argument('--qemu', type=Path, default=REPO / 'build/qemu-system-x86_64')
    ap.add_argument('--spike', type=Path, default=BUILD / 'objects/spike')
    ap.add_argument('--system-config', type=Path, default=BUILD / 'source/riscv-isa-sim/smart/sm_system.cfg')
    ap.add_argument('--cc', type=Path, default=Path('/data/nuclei/gcc/bin/riscv64-unknown-elf-gcc'))
    ap.add_argument('--headers', type=Path, default=HERE.parent / 'p1/evidence/assets/headers/usr/src/linux-headers-6.12.114-0-lts')
    ap.add_argument('--module-cc', type=Path, default=HERE.parent / 'p1/evidence/host-module/gcc-compat')
    ap.add_argument('--bundle', type=Path, default=HERE.parent / 'simu/current')
    args = ap.parse_args()
    args.interactive = False
    args.address_layout = Layout(cards=args.cards, dies=args.dies, pcie_gen=args.pcie_gen)
    work = HERE / 'evidence' / f'customer-image-{args.cards}-{args.dies}-{time.time_ns()}'
    work.mkdir()
    result = dict(passed=False, cards=args.cards, dies=args.dies, iommu=args.iommu,
                  scope='independent-images-with-example-software-monitor',
                  p5_abi_compatibility=False, checks={})
    platform = None

    def check(name, ok):
        result['checks'][name] = bool(ok)
        if not ok:
            raise AssertionError(f'{name}: see {work}')

    try:
        monitor = build_images(work, args.cc)
        images = [(f'{role}.bin', (work / f'{role}.bin').read_bytes(), 0o100644)
                  for role in ('mcu', 'npu', 'mcu-reload', 'npu-reload')]
        kernel, initrd = prepare(work, args, app_source=HERE / 'customer/host.c',
                                extra_files=images, extra_sources=[HERE / 'customer/abi.h'])
        platform = Platform(work, args, args.dies, args.cards, layout=args.address_layout,
                            firmware=monitor, ready_address=0x20020000, ready_value=0x5036494d,
                            guest=dict(kernel=kernel, initrd=initrd, serial=work / 'linux.log',
                                       iommu=args.iommu))
        code = platform.proc.wait(timeout=180)
        log = (work / 'linux.log').read_text(errors='replace')
        expected = args.cards * (args.dies + args.dies // 4 * 2) * 2
        check('linux_exit', code == 0 and 'P6_GUEST_EXIT=0' in log)
        check('independent_image_pass', f'IMAGE_PASS cards={args.cards} dies={args.dies} '
              f'copies={expected} reloads=1 task_queue=off' in log)
        check('all_EP_identified', log.count('IMAGE_EP card=') == args.cards * 2)
        check('initial_download_and_reload', log.count('IMAGE_DOWNLOAD round=') == 2)
        check('real_CP_mailbox_and_data', log.count('IMAGE_CP card=') == expected)
        check('no_guest_failure', 'IMAGE_FAIL' not in log and 'IMAGE_TIMEOUT' not in log and
              'Kernel panic' not in log)
        if args.iommu:
            check('VT_d_enabled', 'DMAR: Intel(R) Virtualization Technology for Directed I/O' in log)
        for card in range(args.cards):
            events = [json.loads(row) for row in
                      (work / f'card{card}/service/events.jsonl').read_text().splitlines()]
            check(f'card{card}_one_backend_through_reload', sum(e['event'] == 'spawn' for e in events) == 1)
            spike_log = (work / f'card{card}/service/epoch-1/spike.log').read_text(errors='replace')
            check(f'card{card}_real_NPU_CP', '[Decode] DMA insn info:' in spike_log)
        result['copies'] = expected
        result['sha256'] = {str(p.relative_to(work)): hashlib.sha256(p.read_bytes()).hexdigest()
                            for p in (monitor, *(work / f'{name}.bin' for name in
                                      ('mcu', 'npu', 'mcu-reload', 'npu-reload')))}
        result['passed'] = True
    finally:
        if platform:
            platform.close()
        save(work / 'results.json', result)
        print('Evidence:', work, flush=True)
    print(f'Independent image {args.cards} cards x {args.dies} die PASS', flush=True)


if __name__ == '__main__':
    main()
