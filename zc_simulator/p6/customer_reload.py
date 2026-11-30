"""P6-only staged per-card image reload, separate from P5 FLR semantics."""
import json
from pathlib import Path
import shlex
import shutil
import subprocess
import threading
import uuid

from boot_config import BootConfig
from customer_desktop import ssh
from customer_launch import HERE


def atomic(path, data):
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(data, indent=2) + '\n')
    tmp.replace(path)


class ReloadController:
    def __init__(self, platform, state, plan):
        self.platform, self.state, self.plan = platform, state, plan
        self.root = Path(state['state']) / 'share/reload'
        (self.root / 'requests').mkdir(parents=True, exist_ok=True)
        self.generation = uuid.uuid4().hex
        self.current = [c.get('boot_config') for c in plan['cards']]
        atomic(self.root / 'enabled.json', dict(platform='p6', cards=state['cards'],
               dies=state['dies'], generation=self.generation))
        self.stopped = threading.Event()
        self.guest_proc = None
        self.worker = threading.Thread(target=self.run, daemon=True)
        self.worker.start()

    def guest(self, spec):
        command = ssh(self.state, 'sudo python3 - ' + shlex.quote(json.dumps(spec)))
        proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, start_new_session=True)
        self.guest_proc = proc
        try:
            out, err = proc.communicate((HERE / 'customer_reload_guest.py').read_text(),
                                       timeout=spec['timeout'] + 20)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            raise RuntimeError('guest timeout; reset may have committed')
        finally:
            self.guest_proc = None
        if proc.returncode:
            raise RuntimeError(err[-3000:] or out[-3000:])
        return json.loads(out)

    def stage(self, request, spec):
        card, die = spec['card'], spec.get('die', 0)
        if type(die) is not int or not 0 <= die < self.state['dies']:
            raise ValueError('invalid die')
        stage = self.platform.work / 'reloads' / request.name
        stage.mkdir(parents=True, exist_ok=False)
        service = Path(self.plan['cards'][card]['service_work'])
        applied = service / 'applied-config.json'
        current = json.loads(applied.read_text())['cfg'] if applied.exists() else self.current[card]
        old = BootConfig(Path(current), self.state['dies']) if current else None
        programs = {p['slot']: dict(p) for p in old.programs} if old else {}
        for core, index, pc in (('mcu', 0, 0x40000000), ('npu', 2, 0x4000000000)):
            if core not in spec:
                continue
            source = request / (core + '.bin')
            if source.is_symlink() or not source.is_file() or not source.stat().st_size:
                raise ValueError('invalid BIN')
            slot = die * 6 + index
            original = programs.get(slot)
            programs[slot] = dict(slot=slot, pc=original['pc'] if original else pc,
                sp=original['sp'] if original else 0x4002000000 - index * 0x10000,
                source=source)
        if not programs or not ('mcu' in spec or 'npu' in spec):
            raise ValueError('reload needs MCU and/or NPU BIN')
        lines = ['runtime_func:1', f'pc_num:{len(programs)}']
        cores = (1, 2, 16, 17, 18, 19)
        for slot, program in sorted(programs.items()):
            target = stage / f'slot{slot}.bin'
            shutil.copyfile(program['source'], target)
            hart = (slot // 6) * 32 + cores[slot % 6]
            lines.append(f'[{hart},{program["pc"]:#x},./{target.name},{program["sp"]:#x}]')
        lines.append(f'ddr_input_num:{len(old.inputs) if old else 0}')
        if old:
            for index, (address, source) in enumerate(old.inputs):
                target = stage / f'data{index}.bin'
                shutil.copyfile(source, target)
                lines.append(f'[{address:#x},./{target.name}]')
        lines.append(f'ddr_output_num:{len(old.outputs) if old else 0}')
        if old:
            lines += [f'[{addr:#x},{target},{size}]' for addr, size, target in old.outputs]
        lines += ['l1buf_input_num:0', 'l1buf_output_num:0']
        cfg = stage / 'firmware.cfg'
        cfg.write_text('\n'.join(lines) + '\n')
        boot = BootConfig(cfg, self.state['dies'])
        # Validate mapped bounds/overlaps before selecting or resetting the card.
        from types import SimpleNamespace
        from config import load
        regions = load(self.plan['cards'][card]['profile']).regions()
        memory = SimpleNamespace(regions=regions, fds=list(range(len(regions))))
        boot.validate(memory)
        return service, dict(cfg=str(cfg), hashes=boot.hashes, request=request.name)

    def poll(self):
        for path in sorted((self.root / 'requests').glob('*/request.json')):
            if self.stopped.is_set():
                return
            result = path.parent / 'result.json'
            if result.exists():
                continue
            selected = False
            try:
                spec = json.loads(path.read_text())
                if spec.get('generation') != self.generation:
                    raise ValueError('stale desktop session')
                card, timeout = spec['card'], spec['timeout']
                if type(card) is not int or not 0 <= card < self.state['cards'] or \
                        type(timeout) is not int or not 1 <= timeout <= 600:
                    raise ValueError('invalid card/timeout')
                if spec.get('ipc'):
                    raise ValueError('P5 BAR4 IPC offset is not the P6 firmware readiness contract')
                service, replacement = self.stage(path.parent, spec)
                pending = service / 'reload-config.json'
                if pending.exists():
                    raise ValueError('unconsumed replacement exists; inspect service logs')
                self.guest(dict(spec, action='preflight'))
                if self.stopped.is_set():
                    raise RuntimeError('desktop is shutting down')
                atomic(pending, replacement)
                selected = True
                reset = self.guest(dict(spec, action='reset'))
                detail = self.guest(dict(spec, action='wait'))
                applied = service / 'applied-config.json'
                if pending.exists() or not applied.exists() or \
                        json.loads(applied.read_text())['request'] != path.parent.name:
                    raise RuntimeError('service did not acknowledge the selected replacement')
                atomic(result, dict(ok=True, card=card, detail=detail, reset=reset,
                                    inputs=replacement['cfg'], qemu_pid=self.state['qemu_pid']))
            except Exception as exc:
                atomic(result, dict(ok=False, error=str(exc), replacement_may_be_active=selected,
                                    note='Inspect card state; no automatic rollback.'))

    def run(self):
        while not self.stopped.is_set():
            self.poll()
            self.stopped.wait(.5)

    def close(self):
        self.stopped.set()
        if self.guest_proc and self.guest_proc.poll() is None:
            self.guest_proc.kill()
        self.worker.join(timeout=5)
        (self.root / 'enabled.json').unlink(missing_ok=True)
