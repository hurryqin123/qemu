#!/usr/bin/env python3
"""Short real Ubuntu acceptance of P6 launch/download/CP/IRQ/card reload.

This checks the P6 software contract; it does not certify the old Host ABI.
"""
import argparse
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import time

from customer_desktop import ssh
from customer_launch import HERE, REPO, save, stop, build_monitor
from run_customer_image import build_images
from p6_layout import Layout


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--launch', choices=('attach', 'desktop', 'two-terminal'), default='desktop')
    ap.add_argument('--cards', type=int, choices=(1, 2, 8), default=2)
    ap.add_argument('--dies', type=int, choices=(4, 8), default=8)
    ap.add_argument('--state', type=Path, default=Path(os.environ.get('ZC_DESKTOP_STATE',
                    REPO / 'zc_simulator/desktop/state')))
    ap.add_argument('--access-trace', action='store_true')
    args = ap.parse_args()
    root = args.state.resolve()
    work = HERE / 'evidence' / f'customer-desktop-{args.launch}-{args.cards}-{args.dies}-{time.time_ns()}'
    work.mkdir()
    result = dict(passed=False, launch=args.launch, cards=args.cards, dies=args.dies,
                  p5_device_abi_compatible=False, checks={})
    processes = []

    def check(name, ok):
        result['checks'][name] = bool(ok)
        if not ok:
            raise AssertionError(name)

    def wait(predicate, timeout=240):
        end = time.monotonic() + timeout
        while not predicate():
            if time.monotonic() >= end or any(p.poll() is not None for p in processes):
                raise TimeoutError('desktop test timeout; inspect ' + str(work))
            time.sleep(.2)

    def guest(command, data=None, timeout=180):
        completed = subprocess.run(ssh(state, command), input=data, text=True,
                                   capture_output=True, timeout=timeout)
        with (work / 'guest.log').open('a') as log:
            log.write(completed.stdout + completed.stderr)
        if completed.returncode:
            raise RuntimeError(completed.stderr[-3000:] or completed.stdout[-3000:])
        return completed.stdout

    try:
        if args.launch == 'desktop':
            command = [sys.executable, str(REPO / 'zc_simulator/desktop/desktop.py'),
                '--platform', 'p6', '--dies', str(args.dies), '--cards', str(args.cards),
                '--state', str(root)]
            if args.access_trace:
                command += ['--access-trace']
            save(work / 'launch-command.json', command)
            with (work / 'desktop.log').open('w') as log:
                processes.append(subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT))
        elif args.launch == 'two-terminal':
            command = [sys.executable, str(REPO / 'zc_simulator/cli/spike.py'), '--platform', 'p6',
                '--mode', 'backend', '--cards', str(args.cards), '--dies', str(args.dies),
                '--work', str(work / 'spike')]
            with (work / 'terminal-A.log').open('w') as log:
                processes.append(subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT))
            wait(lambda: (work / 'spike/backends.json').exists(), 30)
            command = [sys.executable, str(REPO / 'zc_simulator/cli/qemu.py'), '--backends',
                str(work / 'spike/backends.json'), '--guest', 'desktop', '--state', str(root),
                '--work', str(work / 'qemu')]
            if args.access_trace:
                command += ['--access-trace']
            with (work / 'terminal-B.log').open('w') as log:
                processes.append(subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT))
            save(work / 'launch-command.json', command)
        def ready():
            if not (root / 'active.json').exists():
                return False
            s = json.loads((root / 'active.json').read_text())
            return (s.get('platform') == 'p6' and s.get('ready') and not s.get('stopped') and
                    (args.launch == 'attach' or s['supervisor_pid'] == processes[-1].pid))
        wait(ready)
        state = json.loads((root / 'active.json').read_text())
        save(work / 'active.json', state)
        qemu_command = json.loads((Path(state['work']) / 'command.json').read_text())
        if args.launch != 'attach':
            check('access_trace_option_forwarded', sum('access-trace=on' in a for a in qemu_command) ==
                  (args.cards if args.access_trace else 0))
            trace_present = '"platform":"p6"' in (Path(state['work']) / 'qemu.log').read_text()
            check('access_trace_output_matches_option', trace_present == args.access_trace)
        check('selected_topology', (state['cards'], state['dies']) == (args.cards, args.dies))
        check('real_ubuntu_kernel', '6.8.' in guest('uname -r'))
        check('xrdp_active', 'active' in guest('systemctl is-active xrdp'))
        share = root / 'share/p6' / work.name
        share.mkdir()
        build_images(work, Path('/data/nuclei/gcc/bin/riscv64-unknown-elf-gcc'))
        for name in ('mcu', 'npu', 'mcu-reload', 'npu-reload'):
            shutil.copy2(work / f'{name}.bin', share / f'{name}.bin')
        guest_dir = '/mnt/hostshare/p6/' + work.name
        host = (HERE / 'customer/host.c').read_text()
        for name in ('mcu', 'npu', 'mcu-reload', 'npu-reload'):
            host = host.replace(f'"/{name}.bin"', f'"{guest_dir}/{name}.bin"')
        (share / 'host.c').write_text(host)
        for path in (HERE / 'linux/p6_ioctl.h', HERE / 'customer/abi.h'):
            shutil.copy2(path, share / path.name)
        layout = Layout(cards=args.cards, dies=args.dies)
        (share / 'p6_config.h').write_text(''.join(
            f'#define {name} 0x{value:x}ULL\n' for name, value in dict(
                P6_WINDOW=layout.window_size, P6_DDR_OFFSET=layout.ddr_offset,
                P6_INBOUND_OFFSET=layout.inbound_offset, P6_LOW_BASE=layout.low_base,
                P6_LOW_STRIDE=layout.low_stride).items()))
        command = (f'gcc -O2 -Wall -Wextra -Werror -DCARDS={args.cards} -DDIES={args.dies} '
                   f'{guest_dir}/host.c -o /opt/t100/p6/host-test && sudo /opt/t100/p6/host-test')
        output = guest('sudo sh -c ' + shlex.quote(command))
        (work / 'host-test.log').write_text(output)
        expected = args.cards * (args.dies + args.dies // 4 * 2) * 2
        check('download_CP_IRQ_and_new_BIN', f'copies={expected} reloads=1 task_queue=off' in output)
        check('all_EP_dma', output.count('IMAGE_EP card=') == args.cards * 2)
        # The small cfg BIN has an observable per-hart result, then completes.
        cc = '/data/nuclei/gcc/bin/riscv64-unknown-elf-gcc'
        for round in (1, 2):
            source = (HERE / 'customer/cfg_image.S').read_text()
            source = source.replace('    sd t0,0(t2)', f'    addi t0,t0,{round * 256}\n    sd t0,0(t2)')
            (work / f'reload{round}.S').write_text(source)
            subprocess.run([cc, '-nostdlib', '-nostartfiles', '-march=rv64imac_zicsr_zifencei',
                '-mabi=lp64', '-Wl,-T,' + str(HERE / 'customer/image.ld'),
                '-Wl,--defsym=IMAGE_BASE=0x40000000', '-Wl,--build-id=none',
                '-o', str(work / f'reload{round}.elf'), str(work / f'reload{round}.S')],
                check=True, capture_output=True)
            subprocess.run([cc.removesuffix('gcc') + 'objcopy', '-O', 'binary',
                str(work / f'reload{round}.elf'), str(share / f'reload{round}.bin')], check=True)
        # Record card identity/epochs and an untouched peer's data across reset.
        inspector = '''import fcntl,json,mmap,struct,time
from pathlib import Path
rows=[]
for dev in sorted(Path('/sys/bus/pci/devices').iterdir()):
 if (dev/'device').read_text().strip()!='0xabce': continue
 with (dev/'resource0').open('r+b',buffering=0) as f:
  with mmap.mmap(f.fileno(),4096) as r:
   rows.append([struct.unpack_from('<I',r,o)[0] for o in (0x10,0x14,0x1c,0x20)])
print(json.dumps(rows))
'''
        before = json.loads(guest('sudo python3 -', inspector))
        def peer_snapshot():
            code = '''import fcntl,json,struct
values=[]
'''
            for card in range(1, args.cards):
                code += f'''with open('/dev/p6_c{card}_e1','r+b',buffering=0) as f:
 b=bytearray(4112);struct.pack_into('<QII',b,0,0xc000700000,64,0)
 fcntl.ioctl(f,0xc0000000|(4112<<16)|(ord('p')<<8)|2,b,True)
 values.append(bytes(b[16:80]).hex())
'''
            code += 'print(json.dumps(values))\n'
            return json.loads(guest('sudo python3 -', code))
        # Seed distinct peer memory so unchanged epochs alone cannot hide loss.
        seed = 'import fcntl,struct\n'
        for card in range(1, args.cards):
            seed += f'''with open('/dev/p6_c{card}_e0','r+b',buffering=0) as f:
 b=bytearray(4112);struct.pack_into('<QII',b,0,0xc000700000,64,1)
 b[16:80]=bytes((i+{card})%256 for i in range(64))
 fcntl.ioctl(f,0xc0000000|(4112<<16)|(ord('p')<<8)|2,b,True)
'''
        guest('sudo python3 -', seed)
        peer_memory = peer_snapshot()
        for round in (1, 2):
            output = guest(f'sudo python3 /opt/t100/p6/device_reload.py --card 0 '
                f'--die {args.dies - 1} --mcu-bin {guest_dir}/reload{round}.bin --timeout 60', timeout=150)
            check(f'reload{round}_acknowledged', '"ok": true' in output)
            # Verify actual program result using Host DMA through each EP.
            address = (1 << 39) | (args.dies - 1) << 40 | (0x4000700000 + 8)
            expected_hart = ((args.dies - 1) << 5 | 1) + round * 256
            code = f'''import fcntl,json,struct,time
for ep in (0,1):
 with open('/dev/p6_c0_e'+str(ep),'r+b',buffering=0) as f:
  for attempt in range(100):
   b=bytearray(4112);struct.pack_into('<QII',b,0,{address},8,0)
   fcntl.ioctl(f,0xc0000000|(4112<<16)|(ord('p')<<8)|2,b,True)
   value=struct.unpack_from('<Q',b,16)[0]
   if value=={expected_hart}: break
   time.sleep(.05)
  assert value=={expected_hart},(ep,value)
print('RELOADED_IMAGE_EXECUTED')
'''
            check(f'reload{round}_actually_executed_both_EP', 'RELOADED_IMAGE_EXECUTED' in guest('sudo python3 -', code))
            irq_check = '''import fcntl,struct,time
for ep in (0,1):
 with open('/dev/p6_c0_e'+str(ep),'r+b',buffering=0) as f:
  for attempt in range(20):
   info=bytearray(64)
   fcntl.ioctl(f,0x80000000|(64<<16)|(ord('p')<<8)|1,info,True)
   if struct.unpack_from('<Q',info,40)[0]: break
   time.sleep(.05)
  assert struct.unpack_from('<Q',info,40)[0],ep
print('DMA_MSIX_AFTER_RELOAD')
'''
            check(f'reload{round}_both_EP_MSIX_restored', 'DMA_MSIX_AFTER_RELOAD' in guest('sudo python3 -', irq_check))
        after = json.loads(guest('sudo python3 -', inspector))
        check('target_both_EP_card_epoch_advanced', all(a[2] == b[2] + 2
              for a, b in zip(after, before) if a[0] == 0))
        check('other_cards_epochs_preserved', all(a == b for a, b in zip(after, before) if a[0] != 0))
        check('other_cards_memory_preserved', peer_snapshot() == peer_memory)
        plan_path = (work / 'spike/backends.json' if args.launch == 'two-terminal' else
                     Path(state['work']).parent / 'spike/backends.json')
        plan = json.loads(plan_path.read_text())
        for card, backend in enumerate(plan['cards']):
            events = [json.loads(line) for line in
                      (Path(backend['service_work']) / 'events.jsonl').read_text().splitlines()]
            check(f'card{card}_model_restart_count', sum(e['event'] == 'spawn' for e in events) ==
                  (3 if card == 0 else 1))
        # Invalid image must fail before selecting/resetting the card.
        (share / 'empty.bin').write_bytes(b'')
        rejected = subprocess.run(ssh(state, f'sudo python3 /opt/t100/p6/device_reload.py '
            f'--card 0 --mcu-bin {guest_dir}/empty.bin --timeout 30'),
            capture_output=True, text=True, timeout=120)
        (work / 'invalid-reload.log').write_text(rejected.stdout + rejected.stderr)
        check('invalid_BIN_rejected_without_commit', rejected.returncode != 0 and
              '"replacement_may_be_active": false' in rejected.stdout)
        check('invalid_reload_kept_epochs', after == json.loads(guest('sudo python3 -', inspector)))
        marker = share / 'client-open'
        client = None
        try:
            program = f'''from pathlib import Path
import time
with open('/dev/p6_c0_e0','r+b',buffering=0):
 p=Path('{guest_dir}/client-open');p.write_text('ready')
 while p.exists():time.sleep(.1)
'''
            client = subprocess.Popen(ssh(state, 'sudo python3 -c ' + shlex.quote(program)),
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            wait(marker.exists, 15)
            rejected = subprocess.run(ssh(state, f'sudo python3 /opt/t100/p6/device_reload.py '
                f'--card 0 --mcu-bin {guest_dir}/reload2.bin --timeout 30'),
                capture_output=True, text=True, timeout=90)
            (work / 'busy-reload.log').write_text(rejected.stdout + rejected.stderr)
            check('active_Host_client_rejected_without_reset', rejected.returncode != 0 and
                  'card client still open' in rejected.stdout and
                  '"replacement_may_be_active": false' in rejected.stdout)
        finally:
            marker.unlink(missing_ok=True)
            if client:
                try:
                    client.wait(timeout=10)
                finally:
                    stop([client])
        check('busy_reload_kept_epochs', after == json.loads(guest('sudo python3 -', inspector)))
        check('no_kernel_panic_or_BUG', 'BUG:' not in guest('sudo dmesg --level=emerg,alert,crit,err') and
              'Kernel panic' not in (Path(state['work']) / 'serial.log').read_text(errors='replace'))
        result['copies'] = expected
        result['passed'] = True
    finally:
        if processes:
            try:
                # ACPI shutdown, same operation as desktop/control.py stop.
                sys.path.insert(0, str(REPO / 'zc_simulator/desktop'))
                from control import powerdown
                active = json.loads((root / 'active.json').read_text())
                if active.get('supervisor_pid') == processes[-1].pid:
                    powerdown(active)
                    processes[-1].wait(timeout=60)
            finally:
                stop(processes)
        save(work / 'results.json', result)
        print('Evidence:', work, flush=True)
    print('Ubuntu customer P6 workflow PASS', flush=True)


if __name__ == '__main__':
    main()
