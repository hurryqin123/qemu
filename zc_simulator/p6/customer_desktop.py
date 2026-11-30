"""Opt-in Ubuntu entry for the internal P6 customer workflow."""
import fcntl
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import sys
import time

from customer_launch import HERE, REPO, build_monitor, save, stop


def ssh(state, command):
    host = state['bind'] if state['bind'] != '0.0.0.0' else '127.0.0.1'
    root = Path(state['state'])
    return ['ssh', '-i', str(root / 'ssh_key'), '-p', str(state['ssh_port']),
            '-o', 'BatchMode=yes', '-o', 'IdentitiesOnly=yes',
            '-o', 'StrictHostKeyChecking=accept-new',
            '-o', 'UserKnownHostsFile=' + str(root / 'known_hosts'),
            '-o', 'ConnectTimeout=5', 't100@' + host, command]


def stage_share(root):
    share = root / 'share/p6'
    share.mkdir(parents=True, exist_ok=True)
    for name in ('p6_driver.c', 'p6_ioctl.h'):
        shutil.copy2(HERE / 'linux' / name, share / name)
    (share / 'Makefile').write_text('obj-m += p6_driver.o\n')
    shutil.copy2(REPO / 'zc_simulator/desktop/device_reload.py', share / 'device_reload.py')


def install_command(cards):
    # Build for this Ubuntu kernel, without replacing the P5 module or tools.
    script = '''set -eu
test -e /var/lib/t100-desktop-ready
systemctl is-active --quiet xrdp
test -d /lib/modules/$(uname -r)/build
mkdir -p /opt/t100/p6/driver
cp /mnt/hostshare/p6/p6_driver.c /mnt/hostshare/p6/p6_ioctl.h /mnt/hostshare/p6/Makefile /opt/t100/p6/driver/
make -C /lib/modules/$(uname -r)/build M=/opt/t100/p6/driver modules
install -D -m 644 /opt/t100/p6/driver/p6_driver.ko /lib/modules/$(uname -r)/extra/p6_driver.ko
depmod -a
modprobe p6_driver
install -m 755 /mnt/hostshare/p6/device_reload.py /opt/t100/p6/device_reload.py
'''
    for card in range(cards):
        for ep in (0, 1):
            script += f'test -c /dev/p6_c{card}_e{ep}\n'
    script += f'test "$(find /dev -maxdepth 1 -name \'p6_c*_e*\' -type c | wc -l)" -eq {cards * 2}\n'
    script += 'echo P6_DESKTOP_READY\n'
    return 'sudo sh -c ' + shlex.quote(script)


def run(ap, args, plan, work, options, layout):
    from multicard_platform import Platform
    from customer_reload import ReloadController
    root = args.state.resolve()
    if any(not card.get('service_work') for card in plan['cards']):
        ap.error('P6 desktop requires a fresh backend plan with per-card service metadata; restart terminal A')
    root.mkdir(parents=True, exist_ok=True)
    with (root / 'desktop.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            ap.error('desktop state is in use; stop the existing VM before opening its disk')
        for name in ('ubuntu-24.04-desktop.qcow2', 'seed.iso', 'ssh_key'):
            if not (root / name).is_file():
                ap.error('missing desktop input: ' + str(root / name))
        stage_share(root)
        platform = controller = probe = None
        state = None
        stopping = False
        log = (work / 'supervisor.log').open('a', buffering=1)

        def detach(*_):
            os.dup2(log.fileno(), 1)
            os.dup2(log.fileno(), 2)

        def halt(*_):
            nonlocal stopping
            stopping = True
            if platform and platform.proc.poll() is None:
                platform.proc.terminate()

        previous = {sig: signal.getsignal(sig) for sig in
                    (signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGTSTP)}
        signal.signal(signal.SIGTERM, halt)
        signal.signal(signal.SIGINT, halt)
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
        signal.signal(signal.SIGTSTP, signal.SIG_IGN)
        try:
            platform = Platform(work, options, layout.dies, layout.cards, layout=layout,
                backends=plan['cards'], chip0_ep=layout.chip0_ep,
                guest=dict(disk=root / 'ubuntu-24.04-desktop.qcow2', state=root,
                           bind=args.bind, ssh_port=args.ssh_port, rdp_port=args.rdp_port,
                           memory=args.memory, iommu=True, interactive=True,
                           serial=work / 'serial.log'))
            signal.signal(signal.SIGHUP, detach)
            state = dict(platform='p6', state=str(root), supervisor_pid=os.getpid(),
                qemu_pid=platform.proc.pid, qmp=str(platform.qmp_path), work=str(work),
                ssh_port=args.ssh_port, rdp_port=args.rdp_port, bind=args.bind,
                cards=layout.cards, dies=layout.dies, ready=False,
                disk=str(root / 'ubuntu-24.04-desktop.qcow2'),
                backend_ownership='terminal-A', p5_device_abi_compatible=False)
            save(root / 'active.json', state)
            print(json.dumps(state, indent=2), flush=True)
            print('等待 Ubuntu SSH、P6 驱动和 xrdp；未加载 demo 或自动配置 ATU。', flush=True)
            next_probe = next_notice = 0
            started = 0
            while platform.proc.poll() is None and not stopping:
                now = time.monotonic()
                if not state['ready']:
                    if probe:
                        if probe.poll() is None and now - started > 180:
                            probe.kill()
                            probe.wait()
                        if probe.poll() is not None:
                            if probe.returncode == 0:
                                controller = ReloadController(platform, state, plan)
                                state['ready'] = True
                                save(root / 'active.json', state)
                                print('DESKTOP_READY：Ubuntu、P6 双 EP 驱动和 xrdp 已就绪。\n'
                                      f'连接：ZC_DESKTOP_STATE={shlex.quote(str(root))} python3 zc_simulator/desktop/terminal.py\n'
                                      '换镜像：sudo python3 /opt/t100/p6/device_reload.py --card N --die D --mcu-bin FILE\n'
                                      '软件自行配置 PCIe 并启动镜像；关机使用 desktop/control.py stop。', flush=True)
                            probe = None
                            next_probe = now + 5
                    if probe is None and not state['ready'] and now >= next_probe:
                        with (work / 'readiness.log').open('a') as out:
                            probe = subprocess.Popen(ssh(state, install_command(layout.cards)),
                                stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
                        started = now
                    if now >= next_notice and not state['ready']:
                        print(f'正在等待桌面就绪，日志：{work / "readiness.log"}', flush=True)
                        next_notice = now + 30
                elif controller and not controller.worker.is_alive():
                    raise RuntimeError('P6 image reload controller stopped; inspect reload results')
                time.sleep(.5)
            if platform.proc.poll() and not stopping:
                raise RuntimeError(f'QEMU exited {platform.proc.returncode}; see qemu.log')
        finally:
            if controller:
                controller.close()
            if probe and probe.poll() is None:
                probe.kill()
                probe.wait()
            if platform:
                platform.close()
            if state:
                state.update(stopped=True, ready=False)
                save(root / 'active.json', state)
            for sig, handler in previous.items():
                signal.signal(sig, handler)
            log.close()


def desktop_main(ap, args):
    """The desktop command can own terminal A as well as QEMU."""
    if args.dies is None:
        ap.error('--platform p6 requires --dies 4 or 8')
    root = args.state.resolve()
    work = root / 'runs' / f'p6-{args.cards}-{args.dies}-{time.time_ns()}'
    work.mkdir(parents=True)
    cc = Path('/data/nuclei/gcc/bin/riscv64-unknown-elf-gcc')
    firmware = build_monitor(work, cc)
    command = [sys.executable, str(REPO / 'zc_simulator/cli/spike.py'),
        '--platform', 'p6', '--mode', 'backend', '--cards', str(args.cards),
        '--dies', str(args.dies), '--pcie-gen', str(args.pcie_gen),
        '--firmware', str(firmware), '--work', str(work / 'spike')]
    for key in ('cfg', 'mcu_bin', 'npu_bin'):
        if getattr(args, key):
            command += ['--' + key.replace('_', '-'), str(getattr(args, key).resolve())]
    process = None
    try:
        with (work / 'spike-console.log').open('w') as log:
            process = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT,
                                       start_new_session=True)
        end = time.monotonic() + 30
        plan = work / 'spike/backends.json'
        while not plan.is_file():
            if process.poll() is not None or time.monotonic() > end:
                raise RuntimeError('P6 backend failed; see ' + str(work / 'spike-console.log'))
            time.sleep(.05)
        from customer_launch import qemu_main
        args.work, args.guest = work / 'qemu', 'desktop'
        qemu_main(ap, args, json.loads(plan.read_text()))
    finally:
        if process:
            stop([process])
