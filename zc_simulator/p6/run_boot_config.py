#!/usr/bin/env python3
"""Verify P5-style BIN/entry cfg loading on P6, including die > 0 and outputs.

This accepts the DDR configuration syntax. It does not certify P5 device ABI.
"""
import argparse
import json
from pathlib import Path
import struct
import subprocess
import time

from multicard_platform import HERE, REPO, Platform
from p6_cluster import BUILD, save
from p6_layout import Layout
from run_customer_image import build_images


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--dies', type=int, choices=(4, 8), default=8)
    ap.add_argument('--completion', choices=('v2', 'local', 'flat', 'sparse'), default='v2')
    ap.add_argument('--qemu', type=Path, default=REPO / 'build/qemu-system-x86_64')
    ap.add_argument('--spike', type=Path, default=BUILD / 'objects/spike')
    ap.add_argument('--system-config', type=Path, default=BUILD / 'source/riscv-isa-sim/smart/sm_system.cfg')
    ap.add_argument('--cc', type=Path, default=Path('/data/nuclei/gcc/bin/riscv64-unknown-elf-gcc'))
    args = ap.parse_args()
    args.pcie_gen = 4
    work = HERE / 'evidence' / f'boot-config-{args.dies}-{args.completion}-{time.time_ns()}'
    work.mkdir()
    result = dict(passed=False, dies=args.dies, completion=args.completion,
                  checks={}, p5_device_abi_compatible=False)
    platform = None

    def check(name, ok):
        result['checks'][name] = bool(ok)
        if not ok:
            raise AssertionError(name)

    try:
        monitor = build_images(work, args.cc)
        source = HERE / 'customer/cfg_image.S'
        if args.completion != 'v2':
            text = source.read_text()
            # Probe another core's old completion register first. The alias
            # must trap and must not complete that other core's task.
            entry = '''    la t0,trap
    csrw mtvec,t0
    li s1,0
    csrr t0,mhartid
    andi t0,t0,31
    li t1,16
    bltu t0,t1,mcu_slot
    addi t0,t0,-14
    j slot_ready
mcu_slot:
    addi t0,t0,-1
slot_ready:
    mv s0,t0
    addi t0,t0,1
    li t1,6
    remu t0,t0,t1
    slli t0,t0,2
    li t1,0x7c000010
    add t1,t1,t0
    sw zero,0(t1)
'''
            end = '''    csrr t0,mhartid
    andi t1,t0,31
    slli t1,t1,3
    li t2,0x4000700200
    add t2,t2,t1
    sd s1,0(t2)
    mv t0,s0
'''
            if args.completion in ('flat', 'sparse'):
                end += '''    csrr t1,mhartid
    srli t1,t1,5
    li t2,STRIDE
    mul t1,t1,t2
    add t0,t0,t1
'''.replace('STRIDE', '6' if args.completion == 'flat' else '32')
            end += '''    slli t0,t0,2
    li t1,0x7c000010
    add t1,t1,t0
    sw zero,0(t1)
'''
            text = text.replace('_start:\n', '_start:\n' + entry)
            text = text.replace('    li t0,0x7c010030\n    sw zero,0(t0)\n', end)
            text += '''
.balign 4
trap:
    csrr t3,mcause
    li t4,7
    bne t3,t4,1b
    addi s1,s1,1
    csrr t3,mepc
    addi t3,t3,4
    csrw mepc,t3
    mret
'''
            source = work / 'legacy-cfg.S'
            source.write_text(text)
        command = [str(args.cc), '-nostdlib', '-nostartfiles', '-march=rv64imac_zicsr_zifencei',
                   '-mabi=lp64', '-Wl,-T,' + str(HERE / 'customer/image.ld'),
                   '-Wl,--defsym=IMAGE_BASE=0x4000800000', '-Wl,--build-id=none',
                   '-o', str(work / 'cfg.elf'), str(source)]
        subprocess.run(command, check=True, capture_output=True)
        subprocess.run([str(args.cc).removesuffix('gcc') + 'objcopy', '-O', 'binary',
                        str(work / 'cfg.elf'), str(work / 'cfg.bin')], check=True)
        lines = ['runtime_func:1', f'pc_num:{args.dies * 6}']
        for die in range(args.dies):
            for core in (1, 2, 16, 17, 18, 19):
                lines.append(f'[{die * 32 + core}, 0x4000800000, ./cfg.bin]')
        lines += ['ddr_input_num:1', '[0x4000701000, ./seed.bin]', f'ddr_output_num:{args.dies}']
        for die in range(args.dies):
            address = (1 << 39) | die << 40 | 0x4000700000
            lines.append(f'[{address:#x}, ./result-die{die}.bin, 0x1100]')
        lines += ['l1buf_input_num:0', 'l1buf_output_num:0']
        cfg = work / 'firmware.cfg'
        cfg.write_text('\n'.join(lines) + '\n')
        (work / 'seed.bin').write_bytes(bytes(range(128)))
        # Separate result paths per card; exercise a single card to avoid output alias.
        platform = Platform(work, args, args.dies, count=1,
                            firmware=monitor, ready_address=0x20020000, ready_value=0x5036494d,
                            boot_config=cfg)
        end = time.monotonic() + 20
        while platform.rd(platform.regs[0] + 0x24) != 3:
            if time.monotonic() > end:
                raise TimeoutError('cfg BIN completion')
            time.sleep(.01)
        check('clean_model_exit', platform.rd(platform.regs[0] + 0x30) == 0)
        for die in range(args.dies):
            data = (work / f'result-die{die}.bin').read_bytes()
            for core in (1, 2, 16, 17, 18, 19):
                check(f'die{die}_core{core}_real_hart', struct.unpack_from('<Q', data, core * 8)[0] ==
                      (die * 32 + core))
                if args.completion != 'v2':
                    check(f'die{die}_core{core}_spoof_rejected',
                          struct.unpack_from('<Q', data, 0x200 + core * 8)[0] == 1)
            check(f'die{die}_input_isolation', data[0x1000:0x1080] ==
                  (bytes(range(128)) if die == 0 else bytes(128)))
        events = [json.loads(line) for line in
                  (work / 'card0/service/events.jsonl').read_text().splitlines()]
        check('images_loaded', any(e['event'] == 'boot_images_loaded' and
                                  e['programs'] == args.dies * 6 for e in events))
        check('outputs_exported', any(e['event'] == 'boot_outputs_exported' for e in events))
        check('demo_queue_disabled', all(platform.rd(b + 0x408) == 0 for b in platform.regs))
        result['passed'] = True
    finally:
        if platform:
            platform.close()
        save(work / 'results.json', result)
        print('Evidence:', work, flush=True)
    print('P6 cfg BIN startup PASS', flush=True)


if __name__ == '__main__':
    main()
