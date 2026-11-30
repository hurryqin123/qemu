"""Opt-in P6 implementation of the familiar two-terminal launch workflow.

The old P5 launch path is independent. This does not claim its device ABI.
"""
from dataclasses import asdict, replace
import fcntl
import json
import os
from pathlib import Path
import select
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
from model_paths import BUILD
sys.path.insert(0, str(REPO / 'zc_simulator/tools/p6'))
from boot_config import BootConfig
from config import load


def save(path, data):
    path.write_text(json.dumps(data, indent=2) + '\n')


def build_monitor(work, cc):
    src = HERE / 'customer'
    command = [str(cc), '-O2', '-Wall', '-Wextra', '-Werror',
               '-march=rv64imac_zicsr_zifencei', '-mabi=lp64', '-mcmodel=medany',
               '-msmall-data-limit=0', '-ffreestanding', '-fno-builtin',
               '-fno-stack-protector', '-nostdlib', '-nostartfiles',
               '-Wl,--no-relax', '-Wl,--build-id=none',
               '-Wl,-T,' + str(src / 'monitor.ld'), '-o', str(work / 'monitor.elf'),
               str(src / 'monitor.S'), str(src / 'monitor.c')]
    save(work / 'monitor-command.json', command)
    with (work / 'monitor-build.log').open('w') as log:
        subprocess.run(command, check=True, stdout=log, stderr=subprocess.STDOUT, timeout=60)
    return work / 'monitor.elf'


def stop(processes):
    for process in processes:
        if process.poll() is None:
            process.terminate()
    for process in processes:
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def spike_main(ap, args):
    if args.debug:
        ap.error('P6 interactive debugger integration is not implemented; P5 -d is unchanged')
    if args.dies is None:
        ap.error('--platform p6 requires --dies 4 or 8')
    if not 0 <= args.die < args.dies:
        ap.error('--die is outside the selected topology')
    if args.cfg and (args.mcu_bin or args.npu_bin or args.die or args.mcu_addr != 0x40000000):
        ap.error('--cfg owns the core/image addresses; do not combine with BIN/die/address options')
    if args.cores == 'mcu' and args.npu_bin or args.cores == 'npu' and args.mcu_bin:
        ap.error('BIN contradicts --cores')
    # Without payload options, build only the idle loader. Customers download
    # and start their own images after the Host environment has booted.
    model = (args.spike or BUILD / 'objects/spike').resolve()
    system = (args.system_config or BUILD / 'source/riscv-isa-sim/smart/sm_system.cfg').resolve()
    for path in (model, system, *([args.firmware] if args.firmware else [])):
        if not path.is_file():
            ap.error('missing P6 input: ' + str(path))
    if args.cfg:
        try:
            BootConfig(args.cfg, args.dies)
        except (OSError, ValueError) as exc:
            ap.error(str(exc))
    work = args.work.resolve()
    work.mkdir(parents=True, exist_ok=False)
    firmware = args.firmware.resolve() if args.firmware else build_monitor(work, args.cc)
    done = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: done.set())
    processes = []
    with tempfile.TemporaryDirectory(prefix='zc-p6-manual-') as tmp:
        try:
            cards = []
            for card in range(args.cards):
                directory = work / f'card{card}'
                directory.mkdir()
                cfg = None
                if args.cfg:
                    # Preserve cfg-relative paths. Inputs are pinned by the service.
                    cfg = args.cfg.resolve()
                    # Multiple cards must not race to the same output files.
                    if args.cards > 1 and BootConfig(cfg, args.dies).outputs:
                        ap.error('multi-card output cfg requires separate per-card output files; use one card per launcher')
                elif args.mcu_bin or args.npu_bin:
                    lines = ['runtime_func:1']
                    programs = []
                    for core, name, pc in ((1, 'mcu', args.mcu_addr), (16, 'npu', 0x4000000000)):
                        image = getattr(args, name + '_bin')
                        if image:
                            image = image.resolve()
                            # Config syntax is intentionally unquoted, as in P5.
                            if any(c in str(image) for c in ',\n\r[]#') or '//' in str(image):
                                ap.error('BIN path cannot be represented in cfg syntax')
                            programs.append(f'[{args.die * 32 + core},{pc:#x},{image}]')
                    cfg = directory / 'firmware.cfg'
                    cfg.write_text('\n'.join(lines + [f'pc_num:{len(programs)}'] + programs +
                        ['ddr_input_num:0', 'ddr_output_num:0', 'l1buf_input_num:0',
                         'l1buf_output_num:0']) + '\n')
                    BootConfig(cfg, args.dies)
                profile = replace(load(HERE / f'profiles/{args.dies}die-dual-ep.json'),
                                  card_id=card, pcie_gen=args.pcie_gen)
                profile_path = directory / 'profile.json'
                save(profile_path, asdict(profile))
                if args.mode == 'standalone':
                    processes.append(standalone(directory, profile, model, system, firmware, cfg))
                    continue
                path = Path(tmp) / f'card{card}.sock'
                command = [sys.executable, str(REPO / 'zc_simulator/tools/p6/session_service.py'),
                           '--profile', str(profile_path), '--socket', str(path),
                           '--spike', str(model), '--system-config', str(system),
                           '--firmware', str(firmware), '--work', str(directory / 'service'),
                           '--dispatch-v2', '--pcie-proxy', '--ready-mode', 'transport']
                if cfg:
                    command += ['--boot-config', str(cfg)]
                save(directory / 'command.json', command)
                with (directory / 'console.log').open('w') as log:
                    processes.append(subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT))
                cards.append(dict(socket=str(path), profile=str(profile_path),
                                  service_work=str(directory / 'service'),
                                  boot_config=str(cfg) if cfg else None))
            if args.mode == 'standalone':
                print(f'Spike processes: {[p.pid for p, _, _ in processes]}; logs: {work}', flush=True)
                while not done.wait(.1):
                    codes = [p.poll() for p, _, _ in processes]
                    if any(code is not None and code != 0 for code in codes):
                        raise RuntimeError('P6 model failed; inspect card*/spike.log')
                    if all(code is not None for code in codes):
                        for _, memory, boot in processes:
                            if boot:
                                boot.export(memory)
                        save(work / 'results.json', dict(passed=True, cards=args.cards, dies=args.dies))
                        return
                return
            for card, process in zip(cards, processes):
                end = time.monotonic() + 15
                while not Path(card['socket']).is_socket():
                    if process.poll() is not None or time.monotonic() >= end or done.is_set():
                        raise RuntimeError('P6 backend failed; see card*/console.log')
                    done.wait(.02)
            save(work / 'backends.json', dict(schema=2, platform='p6', cards=cards,
                 dies=args.dies, pcie_gen=args.pcie_gen, cores=args.cores,
                 bundle=str(args.bundle.resolve()), p5_device_abi_compatible=False,
                 task_queue=False, firmware_pcie=True))
            print(f'BACKENDS_READY {work / "backends.json"}', flush=True)
            print('P6: one model per card, demo queue off; Host owns PCIe/firmware readiness.', flush=True)
            while not done.wait(.1):
                if any(process.poll() is not None for process in processes):
                    raise RuntimeError('P6 service exited; see card*/console.log')
        finally:
            if args.mode == 'standalone':
                stop([p for p, _, _ in processes])
                for _, memory, _ in processes:
                    for fd in memory.fds:
                        os.close(fd)
            else:
                stop(processes)


def standalone(directory, profile, model, system, firmware, cfg):
    from types import SimpleNamespace
    memory = SimpleNamespace(regions=profile.regions(), fds=[])
    process = None
    try:
        for region in memory.regions:
            fd = os.memfd_create('p6-standalone', os.MFD_ALLOW_SEALING | os.MFD_CLOEXEC)
            memory.fds.append(fd)
            os.ftruncate(fd, region['size'])
            fcntl.fcntl(fd, fcntl.F_ADD_SEALS,
                        fcntl.F_SEAL_GROW | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_SEAL)
        boot = BootConfig(cfg, profile.die_count) if cfg else None
        if boot:
            boot.load(memory)
        command = [str(model), '--runtime-func', '--cfg-file=' + str(system),
                   *profile.spike_topology_args(), '--p6-dispatch-v2',
                   *[f'--p6-shared-ddr={r["base"]:x}:{r["size"]:x}:{fd}'
                     for r, fd in zip(memory.regions, memory.fds)], str(firmware)]
        save(directory / 'command.json', command)
        with (directory / 'spike.log').open('w') as log:
            process = subprocess.Popen([sys.executable,
                str(REPO / 'zc_simulator/tools/p6/exec_model.py'), str(os.getpid()), *command],
                cwd=directory, pass_fds=memory.fds, stdin=subprocess.DEVNULL,
                stdout=log, stderr=subprocess.STDOUT)
        return process, memory, boot
    except BaseException:
        if process:
            stop([process])
        for fd in memory.fds:
            os.close(fd)
        raise


def console(path, process):
    import termios
    import tty
    saved = termios.tcgetattr(sys.stdin) if sys.stdin.isatty() else None
    with socket.socket(socket.AF_UNIX) as conn:
        end = time.monotonic() + 15
        while True:
            try:
                conn.connect(str(path))
                break
            except (FileNotFoundError, ConnectionRefusedError):
                if process.poll() is not None or time.monotonic() >= end:
                    raise RuntimeError('QEMU serial console did not start')
                time.sleep(.01)
        readers = [conn, sys.stdin.buffer]
        try:
            if saved:
                tty.setraw(sys.stdin)
            while process.poll() is None:
                ready, _, _ = select.select(readers, [], [], .1)
                if conn in ready:
                    data = conn.recv(16384)
                    if not data:
                        break
                    sys.stdout.buffer.write(data)
                    sys.stdout.buffer.flush()
                if sys.stdin.buffer in ready:
                    data = sys.stdin.buffer.read1(8192)
                    if not data:
                        readers.remove(sys.stdin.buffer)
                    elif b'\x1d' in data:
                        return
                    else:
                        conn.sendall(data)
        finally:
            if saved:
                termios.tcsetattr(sys.stdin, termios.TCSADRAIN, saved)


def qemu_main(ap, args, plan):
    if args.guest == 'test':
        ap.error('P6 customer launch has no automatic demo; use console or desktop')
    from types import SimpleNamespace
    from multicard_platform import Platform
    from p6_layout import Layout
    from run_linux import prepare
    cards = plan['cards']
    if plan.get('schema') != 2 or len(cards) not in (1, 2, 8):
        ap.error('invalid P6 backend plan')
    layout = Layout(cards=len(cards), dies=plan['dies'], pcie_gen=plan['pcie_gen'])
    for card, info in enumerate(cards):
        cfg = load(info['profile'])
        if (cfg.card_id, cfg.die_count, cfg.pcie_gen) != (card, layout.dies, layout.pcie_gen):
            ap.error('P6 backend profile differs from plan')
        if not Path(info['socket']).is_socket():
            ap.error('start cli/spike.py --platform p6 --mode backend first')
    work = args.work.resolve()
    work.mkdir(parents=True, exist_ok=False)
    options = SimpleNamespace(bundle=Path(plan['bundle']), address_layout=layout,
        cards=layout.cards, dies=layout.dies, pcie_gen=layout.pcie_gen, interactive=False,
        access_trace=getattr(args, 'access_trace', False),
        headers=REPO / 'zc_simulator/p1/evidence/assets/headers/usr/src/linux-headers-6.12.114-0-lts',
        module_cc=REPO / 'zc_simulator/p1/evidence/host-module/gcc-compat',
        qemu=REPO / 'build/qemu-system-x86_64', spike=BUILD / 'objects/spike',
        system_config=BUILD / 'source/riscv-isa-sim/smart/sm_system.cfg')
    if args.guest == 'desktop':
        from customer_desktop import run
        return run(ap, args, plan, work, options, layout)
    init = b'''#!/bin/busybox sh
/bin/busybox mount -t proc proc /proc
/bin/busybox mount -t sysfs sysfs /sys
/bin/busybox mount -t devtmpfs devtmpfs /dev
export PATH=/bin
/bin/busybox insmod /p6_driver.ko || /bin/busybox poweroff -f
echo ZC_CONSOLE_READY
exec /bin/busybox setsid /bin/busybox cttyhack /bin/busybox sh
'''
    kernel, initrd = prepare(work, options, init_script=init, include_app=False)
    platform = None
    try:
        platform = Platform(work, options, layout.dies, layout.cards, layout=layout,
            backends=cards, chip0_ep=layout.chip0_ep,
            guest=dict(kernel=kernel, initrd=initrd, serial=work / 'linux.log',
                       interactive=True, iommu=True, memory=args.memory))
        save(work / 'console.json', dict(socket=str(platform.console_path),
             qemu_pid=platform.proc.pid, backend_ownership='terminal-A',
             task_queue=False, address_tables_installed=False))
        print('P6 console; configure ATU and load/run customer images in the guest. Ctrl-] stops QEMU.', flush=True)
        console(platform.console_path, platform.proc)
        if platform.proc.poll() is not None and platform.proc.returncode:
            raise SystemExit(platform.proc.returncode)
    except KeyboardInterrupt:
        pass
    finally:
        if platform:
            platform.close()
