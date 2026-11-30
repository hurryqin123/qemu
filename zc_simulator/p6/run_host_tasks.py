#!/usr/bin/env python3
"""Real Host task submission, per-EP completion/IRQ and four/eight-die execution."""
import argparse
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import time

from run_memory import QTest, REPO, HERE
from run_global_p2p import digest
from config import load

TASK_BASE = 0x20200000


def compile_probe(work, cc, dies, *, task_mailbox=False, notify_test_hooks=False):
    elf = work / 'host-tasks.elf'
    command = [str(cc), '-O2', '-g', '-march=rv64imac_zicsr', '-mabi=lp64',
               '-mcmodel=medany', '-msmall-data-limit=0', '-ffreestanding',
               '-fno-builtin', '-fno-stack-protector', '-nostdlib', '-nostartfiles',
               '-Wl,--no-relax', '-Wl,--build-id=none', '-I' + str(REPO / 'include'),
               '-Wl,-T,' + str(HERE / 'runtime/link.ld'), f'-DDIE_COUNT={dies}',
               f'-DP6_TASK_MAILBOX={int(task_mailbox)}',
               f'-DP6_NOTIFY_TEST_HOOKS={int(notify_test_hooks)}',
               '-o', str(elf), str(HERE / 'runtime/host_tasks.S'),
               str(HERE / 'runtime/dma_cp.S'),
               str(HERE / 'runtime/host_tasks.c'), str(HERE / 'runtime/task_notify.c')]
    (work / 'compile-command.json').write_text(json.dumps(command, indent=2) + '\n')
    run = subprocess.run(command, capture_output=True, text=True)
    (work / 'compile.log').write_text(run.stdout + run.stderr)
    run.check_returncode()
    return elf


def case(work, args, dies):
    cfg = load(HERE / f'profiles/{dies}die-dual-ep.json')
    total = dies * 6
    all_mask = sum((0x3c if args.dma_cp else 0x3f) << (6 * d) for d in range(dies))
    elf = compile_probe(work, args.cc, dies, task_mailbox=args.task_mailbox,
                        notify_test_hooks=args.task_mailbox)
    result = dict(passed=False, checks={}, die_count=dies, elf_sha256=digest(elf),
                  scope='experimental-Host-DMA-CP' if args.dma_cp else 'experimental-Host-XOR32-task-queue',
                  npu_operators_tested=args.dma_cp)
    qemu = service = None
    stale_fd = None
    serial = 0
    service_work = work / 'service'

    def check(name, ok):
        result['checks'][name] = bool(ok)
        if not ok:
            raise AssertionError(name)

    def wait_for(name, predicate):
        end = time.monotonic() + args.timeout
        while not predicate():
            if service.poll() is not None or (qemu and qemu.proc.poll() is not None):
                raise RuntimeError(f'{name}: service/QEMU exited')
            if time.monotonic() >= end:
                raise TimeoutError(name)
            time.sleep(.005)

    def reg(ep, off):
        return qemu.rd(qemu.regs[ep] + off)

    def wr(ep, off, value):
        qemu.wr(qemu.regs[ep] + off, value)

    def read(ep, address):
        qemu.window(ep, address)
        return qemu.rd(qemu.windows[ep])

    def write(ep, address, value):
        qemu.window(ep, address)
        qemu.wr(qemu.windows[ep], value)

    def read64(ep, address):
        return read(ep, address) | read(ep, address + 4) << 32

    def events():
        return [json.loads(line) for line in
                (service_work / 'events.jsonl').read_text().splitlines() if line]

    def pid(epoch):
        return next(e['pid'] for e in events() if e['event'] == 'spawn' and e['epoch'] == epoch)

    def ready(epoch):
        wait_for(f'epoch{epoch} task firmware ready', lambda: all(reg(e, 0x408) for e in (0, 1)))
        check(f'e{epoch}_task_ready_separate_from_full_model_ready',
              all(reg(e, 0x08) == 5 and reg(e, 0x1c) == epoch for e in (0, 1)))

    def restore(ep):
        for off, value in [(0x10, qemu.regs[ep]), (0x14, 0),
                           (0x18, qemu.windows[ep]), (0x1c, 0), (4, 6)]:
            qemu.cfgwrite(ep, off, value)

    def stage(ep, task):
        for off, key in ((0x418, 'mask'), (0x420, 'source'),
                         (0x428, 'dest'), (0x438, 'gate')):
            qemu.reg64(ep, off, task[key])
        for off, key in ((0x410, 'id'), (0x414, 'opcode'),
                         (0x430, 'words'), (0x434, 'seed')):
            wr(ep, off, task[key])

    def setup(ep, task_id, mask, *, held=False, words=137):
        nonlocal serial
        serial += 1
        if args.dma_cp:
            words = max(8, words // 8 * 8)
        offset = 0x400000 + serial * 0x10000
        source = cfg.regions()[1 + serial % dies]['base'] + offset
        dest = cfg.regions()[1 + (serial + dies - 1) % dies]['base'] + offset + 0x4000
        gate = cfg.regions()[-1]['base'] + offset + 0x8000 if held else 0
        seed = 0x91b00000 | serial
        values = [0x12300000 | (serial << 12) | i for i in range(words)]
        host = 0x13000000 + ep * 0x10000
        qemu.write(host, b''.join(v.to_bytes(4, 'little') for v in values))
        qemu.submit(ep, source, host, words * 4, 1)
        qemu.step(10)
        check(f't{serial}_input_dma', reg(ep, 0x11c) == 2)
        if gate:
            write(1 - ep, gate, 0)
        return dict(id=task_id, opcode=2 if args.dma_cp else 1, mask=mask, source=source, dest=dest,
                    words=words, seed=0 if args.dma_cp else seed, gate=gate,
                    expected=b''.join((v if args.dma_cp else v ^ seed).to_bytes(4, 'little') for v in values),
                    tag=serial)

    def submit(ep, task):
        stage(ep, task)
        wr(ep, 0x40c, 0)
        previous = reg(ep, 0x478)
        wr(ep, 0x440, 1)
        check(f't{task["tag"]}_ep{ep}_accepted',
              reg(ep, 0x40c) == 0 and reg(ep, 0x478) == previous + 1 and reg(ep, 0x444) == 0)
        return dict(task, ep=ep, sequence=previous + 1,
                    ep_epoch=reg(ep, 0x20), card_epoch=reg(ep, 0x1c))

    def active(task):
        ep = task['ep']
        wait_for(f't{task["tag"]} actual cores running', lambda:
                 reg(ep, 0x474) and read(ep, TASK_BASE + 0x18) == 4 and
                 read(ep, TASK_BASE + 0x20) == ep)
        check(f't{task["tag"]}_actual_dispatch_mask',
              read64(ep, TASK_BASE + 0x60) == task['mask'])

    def complete(task, status=2, exit_code=0, *, ack=True, verify_data=True):
        ep, tag = task['ep'], task['tag']
        wait_for(f't{tag} EP completion', lambda: reg(ep, 0x44c) == 1)
        check(f't{tag}_identity_and_result',
              [reg(ep, off) for off in (0x450, 0x454, 0x458, 0x45c, 0x460, 0x464)] ==
              [task['id'], status, exit_code, task['card_epoch'], task['ep_epoch'], task['sequence']])
        check(f't{tag}_completion_mask', reg(ep, 0x468) | reg(ep, 0x46c) << 32 == task['mask'])
        if verify_data:
            verify_result(task)
        if ack:
            wr(ep, 0x470, task['sequence'])
            check(f't{tag}_ack_returns_credit', reg(ep, 0x444) == 1 and reg(ep, 0x44c) == 0)

    def verify_result(task, diagnostics=False):
        if args.dma_cp and diagnostics:
            slots = [s for s in range(total) if task['mask'] >> s & 1]
            blocks = task['words'] // 8
            sizes = {s: (blocks * (r + 1) // len(slots) - blocks * r // len(slots)) * 32
                     for r, s in enumerate(slots)}
            executed = sum(1 << s for s, n in sizes.items() if n)
            check(f't{task["tag"]}_CP_executed_mask', read64(0, TASK_BASE + 0x70) == executed)
            actual = [read(0, TASK_BASE + 0x100 + s * 4) for s in range(total)]
            check(f't{task["tag"]}_CP_partition_bytes',
                  actual == [sizes.get(s, 0) for s in range(total)] and sum(actual) == task['words'] * 4)
        for ep in (0, 1):
            host = 0x14000000 + ep * 0x10000
            qemu.submit(ep, task['dest'], host, task['words'] * 4, 2)
            qemu.step(10)
            check(f't{task["tag"]}_ep{ep}_result_dma', reg(ep, 0x11c) == 2 and
                  qemu.read(host, task['words'] * 4) == task['expected'])

    def irq_setup():
        for ep in (0, 1):
            table = qemu.regs[ep] + 0x2000
            qemu.wr(table, 0x15000000 + ep * 4)
            qemu.wr(table + 4, 0)
            qemu.wr(table + 8, 0x60000000 + ep)
            qemu.wr(table + 12, 0)
            cap = qemu.msix(ep)
            qemu.cfgwrite(ep, cap, qemu.cfgread(ep, cap) | (1 << 31))
            # Flush prior DMA pending, then mask and clear the IRQ destination.
            qemu.wr(table + 12, 0)
            qemu.wr(0x15000000 + ep * 4, 0)
            qemu.wr(table + 12, 1)

    def restart(epoch):
        wr(1, 0x28, 1)
        ready(epoch)
        check(f'e{epoch}_old_completions_removed', all(
            reg(ep, 0x44c) == 0 and reg(ep, 0x444) == 1 for ep in (0, 1)))

    try:
        with tempfile.TemporaryDirectory(prefix='p6-host-tasks-') as tmp:
            socket_path = Path(tmp) / 'session.sock'
            command = [sys.executable, str(REPO / 'zc_simulator/tools/p6/session_service.py'),
                       '--profile', str(HERE / f'profiles/{dies}die-dual-ep.json'),
                       '--socket', str(socket_path), '--work', str(service_work),
                       '--spike', str(args.spike), '--system-config', str(args.system_config),
                       '--firmware', str(elf), '--dispatch-v2']
            (work / 'service-command.json').write_text(json.dumps(command, indent=2) + '\n')
            with (work / 'service.log').open('w') as log:
                service = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT)
            wait_for('supervisor listening', socket_path.exists)
            qemu = QTest(work, args.qemu, cfg, session_socket=socket_path,
                         session_timeout_ms=1000, task_queue=True, qmp=True)
            ready(1)
            check('task_abi_identity', all(reg(ep, 0x400) == 0x50365451 and
                  reg(ep, 0x404) == 1 for ep in (0, 1)))
            valid = setup(0, 1, all_mask)
            bad = {
                'zero_mask': dict(mask=0), 'high_mask': dict(mask=1 << total),
                'unknown_opcode': dict(opcode=3), 'zero_words': dict(words=0),
                'huge_words': dict(words=0xffffffff if args.dma_cp else 4097), 'unaligned_source': dict(source=valid['source'] + 1),
                'unaligned_dest': dict(dest=valid['dest'] + 1),
                'unknown_global': dict(source=0xfc000000000),
                'ddr0_source': dict(source=0x20000000),
                'ddr0_dest': dict(dest=0x20000000),
                'cross_region': dict(dest=cfg.regions()[-1]['base'] + (1 << 38) - 4),
                'partial_alias': dict(dest=valid['source'] + 4),
                'invalid_gate': dict(gate=0x20010000),
                'unaligned_gate': dict(gate=valid['source'] + 1),
                'stack_source': dict(source=cfg.regions()[1]['base'] + 0xfa0000),
                'stack_dest': dict(dest=cfg.regions()[-1]['base'] + 0xffffff - 3),
                'stack_crossing': dict(dest=cfg.regions()[-1]['base'] + 0xfa0000 - 4),
                'stack_gate': dict(gate=cfg.regions()[-1]['base'] + 0xff0000),
            }
            if args.dma_cp:
                bad.update(mcu_mask=dict(mask=1), mixed_mcu_mask=dict(mask=all_mask | 1),
                           cp_seed=dict(seed=1), cp_length=dict(words=9),
                           cp_source_alignment=dict(source=valid['source'] + 4),
                           cp_dest_alignment=dict(dest=valid['dest'] + 4))
            for name, changes in bad.items():
                stage(0, dict(valid, **changes))
                wr(0, 0x40c, 0)
                wr(0, 0x440, 1)
                check('reject_' + name, reg(0, 0x40c) == 3 and reg(0, 0x478) == 0 and
                      reg(0, 0x44c) == 0 and reg(0, 0x444) == 1)
            wr(0, 0x470, 1)
            check('ack_empty_rejected', reg(0, 0x40c) == 5 and reg(0, 0x444) == 1)
            # Each EP accepts the same numeric request ID; the first is held so
            # the second remains queued, making backpressure checks deterministic.
            a = setup(0, 77, all_mask, held=True)
            b = setup(1, 77, all_mask, held=True)
            irq_setup()
            a = submit(0, a)
            active(a)
            b = submit(1, b)
            check('ep1_queued_while_ep0_computes', reg(1, 0x448) == 1 and reg(1, 0x474) == 0)
            wr(0, 0x410, 999)  # Staging writes cannot mutate the in-flight snapshot.
            wr(0, 0x440, 1)
            check('busy_submit_rejected_without_identity_change', reg(0, 0x40c) == 2 and
                  read(1, TASK_BASE + 0x28) == 77 and reg(0, 0x478) == a['sequence'])
            wr(1, 0x470, a['sequence'])
            check('sibling_cannot_ack_active_task', reg(1, 0x40c) == 5 and reg(0, 0x474) == 1)
            write(1, a['gate'], 1)
            wait_for('EP0 task completion IRQ pending', lambda: reg(0, 0x44c) == 1)
            active(b)
            check('completion_irq_belongs_only_to_ep0',
                  reg(0, 0x3000) & 1 and not (reg(1, 0x3000) & 1))
            qemu.wr(qemu.regs[0] + 0x200c, 0)
            check('unmask_delivers_task_irq_ep0', qemu.rd(0x15000000) == 0x60000000 and
                  qemu.rd(0x15000004) == 0 and not (reg(0, 0x3000) & 1))
            complete(a, ack=False, verify_data=False)
            wr(0, 0x440, 1)
            check('unacked_completion_blocks_reuse', reg(0, 0x40c) == 2 and reg(0, 0x450) == 77)
            wr(0, 0x470, a['sequence'] + 1)
            check('wrong_ack_preserves_completion', reg(0, 0x40c) == 5 and reg(0, 0x44c) == 1)
            wr(0, 0x470, a['sequence'])
            write(0, b['gate'], 1)
            wait_for('EP1 task completion IRQ pending', lambda: reg(1, 0x44c) == 1)
            check('completion_irq_belongs_only_to_ep1', reg(1, 0x3000) & 1 and
                  not (reg(0, 0x3000) & 1) and qemu.rd(0x15000004) == 0)
            qemu.wr(qemu.regs[1] + 0x200c, 0)
            check('unmask_delivers_task_irq_ep1', qemu.rd(0x15000004) == 0x60000001 and
                  not (reg(1, 0x3000) & 1))
            # Reading the durable head repeatedly must not synthesize a new IRQ.
            qemu.wr(0x15000004, 0)
            for _ in range(4):
                check('completion_head_read_is_stable', reg(1, 0x450) == 77)
            check('completion_head_read_does_not_reinterrupt', qemu.rd(0x15000004) == 0)
            verify_result(a)
            complete(b)

            # Reuse ID after ACK, sparse masks spanning the 32-bit boundary.
            sparse = sum(1 << s for s in ({2 if args.dma_cp else 0, total - 1} |
                         ({29 if args.dma_cp else 31, 32} if total > 32 else set())))
            c = submit(0, setup(0, 77, sparse, held=True, words=4096))
            active(c)
            d = submit(1, setup(1, 78, sparse, held=True))
            old_ep_epoch, sibling_epoch = reg(0, 0x20), reg(1, 0x20)
            first_pid = pid(1)
            qemu.flr(0)
            restore(0)
            check('flr_preserves_sibling_queue_card_and_model', reg(0, 0x20) == old_ep_epoch + 1 and
                  reg(1, 0x20) == sibling_epoch and reg(1, 0x448) == 1 and pid(1) == first_pid and
                  reg(0, 0x1c) == 1 and reg(0, 0x44c) == 0)
            e = submit(0, setup(0, 77, 1 << (total - 1), held=True))
            write(1, c['gate'], 1)
            active(d)
            verify_result(c)
            check('old_ep_epoch_completion_is_discarded', reg(0, 0x44c) == 0)
            write(0, d['gate'], 1)
            complete(d)
            active(e)
            write(1, e['gate'], 1)
            wait_for('new EP epoch task completed', lambda: reg(0, 0x44c) == 1)
            wr(0, 0x470, c['sequence'])
            check('stale_ack_after_flr_cannot_consume_new_completion',
                  reg(0, 0x40c) == 5 and reg(0, 0x44c) == 1 and e['sequence'] > c['sequence'])
            complete(e)
            check('reused_id_completion_is_new_ep_epoch', e['ep_epoch'] != c['ep_epoch'])

            # A failed model must complete both accepted entries, including the
            # sibling request which has not been dispatched at all.
            f = submit(0, setup(0, 90, all_mask, held=True))
            active(f)
            g = submit(1, setup(1, 90, sparse, held=True))
            for entry in Path(f'/proc/{qemu.proc.pid}/fd').iterdir():
                try:
                    if os.readlink(entry).startswith(f'/memfd:zc-p6-card0-epoch1-ddr{dies} '):
                        stale_fd = os.open(entry, os.O_RDWR | os.O_CLOEXEC)
                        break
                except FileNotFoundError:
                    continue
            check('retained_old_backing', stale_fd is not None)
            os.kill(first_pid, signal.SIGKILL)
            wait_for('model failure', lambda: reg(0, 0x24) == 4 and reg(1, 0x24) == 4)
            reason = reg(0, 0x2c)
            complete(f, status=3, exit_code=reason, verify_data=False)
            complete(g, status=3, exit_code=reason, verify_data=False)
            wr(0, 0x440, 1)
            check('failed_model_rejects_new_tasks', reg(0, 0x40c) == 1 and reg(0, 0x408) == 0)
            restart(2)
            os.pwrite(stale_fd, b'\xde\xad\xbe\xef', 0x400000)
            check('old_ddr_write_cannot_corrupt_new_epoch',
                  read(1, cfg.regions()[-1]['base'] + 0x400000) == 0)
            h = submit(1, setup(1, 90, all_mask))
            wait_for('new card epoch task completed', lambda: reg(1, 0x44c) == 1)
            wr(1, 0x470, g['sequence'])
            check('stale_ack_after_card_restart_cannot_consume_new_completion',
                  reg(1, 0x40c) == 5 and reg(1, 0x44c) == 1 and h['sequence'] > g['sequence'])
            complete(h)
            # Whole-machine reset must discard queued work and create fresh DDR.
            i = submit(0, setup(0, 91, sparse, held=True))
            active(i)
            qemu.system_reset()
            for ep in (0, 1):
                restore(ep)
            ready(3)
            check('system_reset_drops_old_task_completion', all(reg(ep, 0x44c) == 0 for ep in (0, 1)))
            j = submit(0, setup(0, 91, sparse))
            complete(j)
            # Queued FLR drops only that EP's accepted request. Its destination
            # stays untouched; a fresh request can use the same numeric ID.
            k = submit(1, setup(1, 0, all_mask, held=True, words=1))
            active(k)
            dropped = submit(0, setup(0, 92, sparse))
            qemu.flr(0)
            restore(0)
            check('queued_flr_drops_only_own_request', reg(0, 0x448) == 0 and
                  reg(0, 0x44c) == 0 and reg(1, 0x474) == 1)
            replacement = setup(0, 92, all_mask, words=1)
            replacement['dest'] = replacement['source']
            replacement = submit(0, replacement)
            write(0, k['gate'], 1)
            complete(k)
            complete(replacement)
            check('queued_flr_task_did_not_write_result', read(1, dropped['dest']) == 0)
            if args.dma_cp:
                if args.task_mailbox:
                    # No sibling queued: diagnostics belong to this sequence.
                    # Include empty partitions and back-to-back full masks.
                    records = []
                    for index, length in enumerate((8, 4096, 136)):
                        task = submit(index % 2, setup(index % 2, 300 + index, all_mask,
                                                      held=True, words=length))
                        active(task)
                        wait_for('mailbox receiver ready', lambda: read(0, 0x20200804) == 1)
                        check(f'notify{index}_no_completion_before_CP',
                              read64(0, 0x20200818) == 0 and reg(task['ep'], 0x44c) == 0)
                        if index == 1:
                            write(0, 0x20200834, 1)  # Test-only pause of actual IRQ servicing.
                        write(1 - task['ep'], task['gate'], 1)
                        if index == 1:
                            wait_for('all NPU workers completed while receiver paused', lambda:
                                     all(read(0, 0x20200840 + s * 4) == task['sequence']
                                         for s in range(total) if all_mask >> s & 1))
                            check('notify_held_IRQ_prevents_task_completion',
                                  read64(0, 0x20200818) == 0 and
                                  read(0, 0x2020080c) == 0 and reg(task['ep'], 0x44c) == 0)
                            write(1, 0x20200834, 0)
                        complete(task)
                        expected_harts = [d * 32 + c for d in range(dies) for c in (16, 17, 18, 19)]
                        actual_harts = [read(0, 0x20200900 + s * 4) for s in range(total)
                                        if all_mask >> s & 1]
                        check(f'notify{index}_actual_IRQ_receiver',
                              read(0, 0x20200800) == 0x50364e31 and
                              read(0, 0x2020080c) > 0 and read(0, 0x2020082c) == 1 and
                              read(0, 0x20200830) == 0)
                        check(f'notify{index}_all_slots_exact_sequence_and_hart',
                              read64(0, 0x20200810) == all_mask and
                              read64(0, 0x20200818) == all_mask and
                              actual_harts == expected_harts and
                              all(read(0, 0x20200840 + s * 4) == task['sequence']
                                  for s in range(total) if all_mask >> s & 1))
                        check(f'notify{index}_receiver_reclaimed_with_workers',
                              read64(0, 0x20200820) == all_mask | 1 and
                              read64(0, 0x20200838) == all_mask | 1)
                        records.append(dict(sequence=task['sequence'], words=length,
                                            interrupts=read(0, 0x2020080c),
                                            channels=read(0, 0x20200828), harts=actual_harts))
                    result['task_mailbox_records'] = records
                # Ordered all-pair cross-die routes, both EP submitters and every
                # NPU issuer. Buffers are guarded and checked through both EPs.
                routes = []
                for src_die in range(dies):
                    for dst_die in range(dies):
                        if src_die == dst_die:
                            continue
                        index = len(routes)
                        ep = index % 2
                        slot = (index % dies) * 6 + 2 + (index // dies) % 4
                        task = setup(ep, 100 + index, 1 << slot,
                                     words=(8, 136, 4096)[index % 3])
                        offset = 0x2000000 + index * 0x10000
                        task['source'] = cfg.regions()[1 + src_die]['base'] + offset
                        task['dest'] = cfg.regions()[1 + dst_die]['base'] + offset + 0x8000
                        guard = bytes(range(32))
                        poisoned = bytes(b ^ 0xff for b in task['expected'])
                        for addr, data in ((task['source'], task['expected']), (task['dest'], poisoned)):
                            qemu.write(0x13000000, guard + data + guard)
                            qemu.submit(ep, addr - 32, 0x13000000, len(data) + 64, 1)
                            qemu.step(10)
                            check(f'route{index}_{addr:x}_input', reg(ep, 0x11c) == 2)
                        task = submit(ep, task)
                        complete(task)
                        verify_result(task, diagnostics=True)
                        for reader in (0, 1):
                            for field in ('source', 'dest'):
                                qemu.submit(reader, task[field] - 32, 0x14000000,
                                            len(task['expected']) + 64, 2)
                                qemu.step(10)
                                check(f'route{index}_ep{reader}_{field}_guards_and_data',
                                      reg(reader, 0x11c) == 2 and
                                      qemu.read(0x14000000, len(task['expected']) + 64) ==
                                      guard + task['expected'] + guard)
                        routes.append(dict(source_die=src_die, dest_die=dst_die, ep=ep,
                                           slot=slot, words=task['words']))
                result['cross_die_routes'] = routes
                # Same-die, distinct buffers, separate from the in-place case.
                task = setup(1, 200, all_mask, words=4096)
                task['dest'] = task['source'] + 0x8000
                complete(submit(1, task))
                verify_result(task, diagnostics=True)
                # Switch opcodes in the same firmware session, including MCU
                # scalar workers, then reuse all NPU CP engines.
                mixed = setup(0, 201, (1 << total) - 1, words=136)
                mixed.update(opcode=1, seed=0x5a5a5a5a)
                mixed['expected'] = b''.join(
                    (int.from_bytes(mixed['expected'][i:i + 4], 'little') ^ mixed['seed']).to_bytes(4, 'little')
                    for i in range(0, len(mixed['expected']), 4))
                complete(submit(0, mixed))
                final = submit(1, setup(1, 202, all_mask, words=4096))
                complete(final)
                verify_result(final, diagnostics=True)
                if args.task_mailbox:
                    # Real blocked CP task, live model heartbeats, sibling queued.
                    blocked = submit(0, setup(0, 401, all_mask, held=True))
                    active(blocked)
                    waiting = submit(1, setup(1, 402, all_mask))
                    complete(blocked, status=3, exit_code=8, verify_data=False)
                    complete(waiting, status=3, exit_code=8, verify_data=False)
                    check('real_CP_no_progress_timeout_invalidates_both_EP',
                          all(reg(ep, 0x24) == 4 and reg(ep, 0x2c) == 8 for ep in (0, 1)))
                    restart(4)
                    check('restart_clears_mailbox_task_sequences',
                          read64(0, 0x20200818) == 0 and read(0, 0x2020080c) == 0)
                    recovered = submit(1, setup(1, 401, all_mask))
                    complete(recovered)
                    check('real_CP_notifies_after_timeout_restart',
                          read64(0, 0x20200818) == all_mask and read(0, 0x2020080c) > 0)
            final_pid = pid(4 if args.dma_cp and args.task_mailbox else 3)
            qemu.close()
            qemu = None
            wait_for('disconnect reaps task model', lambda: any(e['event'] == 'reaped' and
                     e['pid'] == final_pid for e in events()))
            live, ordered = set(), True
            for event in events():
                if event['event'] == 'spawn':
                    ordered &= not live
                    live.add(event['pid'])
                elif event['event'] == 'reaped':
                    live.discard(event['pid'])
            check('one_model_per_card_all_reaped', ordered and not live)
            if args.dma_cp:
                logs = [p.read_text() for p in service_work.glob('epoch-*/spike.log')]
                text = '\n'.join(logs)
                issuers = set(tuple(map(int, m)) for m in re.findall(
                    r'Chip(\d+) Die(\d+) Core(\d+) .*\[Decode\] DMA insn info:', text))
                expected = {(d // 4, d % 4, c) for d in range(dies) for c in range(4)}
                check('model_decoded_DMA_on_every_NPU', issuers == expected)
                check('model_decoded_real_CP_descriptors', text.count('DMACPDesc <dma_op:0,') >= len(routes))
                check('model_has_no_CP_errors_or_warnings', '\x1b[0;31m[mdl]' not in text and
                      '\x1b[0;33m[mdl]' not in text)
                result['decoded_dma_issuers'] = sorted(issuers)
                result['decoded_cp_descriptors'] = text.count('DMACPDesc <dma_op:0,')
            result['passed'] = True
    finally:
        if qemu:
            qemu.close()
        if service and service.poll() is None:
            service.terminate()
            try:
                service.wait(timeout=5)
            except subprocess.TimeoutExpired:
                service.kill()
                service.wait(timeout=5)
        if stale_fd is not None:
            os.close(stale_fd)
        (work / 'results.json').write_text(json.dumps(result, indent=2) + '\n')
    return result


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--spike', type=Path, required=True)
    ap.add_argument('--system-config', type=Path, required=True)
    ap.add_argument('--qemu', type=Path, default=REPO / 'build/qemu-system-x86_64')
    ap.add_argument('--cc', type=Path, default=Path('/data/nuclei/gcc/bin/riscv64-unknown-elf-gcc'))
    ap.add_argument('--timeout', type=float, default=20)
    ap.add_argument('--dma-cp', action='store_true', help='Run real NPU CP instructions instead of XOR32')
    ap.add_argument('--task-mailbox', action='store_true',
                    help='Compile opt-in CP completion mailbox firmware (requires mailbox-adapted Spike)')
    args = ap.parse_args()
    for field in ('spike', 'system_config', 'qemu', 'cc'):
        setattr(args, field, getattr(args, field).resolve())
    prefix = ('dma-cp' if args.dma_cp else 'host-tasks') + ('-notify' if args.task_mailbox else '')
    work = HERE / 'evidence' / f'{prefix}-{time.time_ns()}'
    work.mkdir(parents=True)
    sources = [Path(__file__), HERE / 'runtime/host_tasks.c', HERE / 'runtime/host_tasks.S',
               HERE / 'runtime/dma_cp.S',
               HERE / 'runtime/task_notify.c', HERE / 'runtime/task_notify.h',
               HERE / 'runtime/irq_context.inc',
               HERE / 'runtime/link.ld', REPO / 'hw/misc/zc-pcie-p6.c',
               REPO / 'include/hw/misc/zc-p6-task.h', HERE / 'run_memory.py',
               REPO / 'zc_simulator/tools/p6/session_service.py']
    result = dict(passed=False, cases={}, spike_sha256=digest(args.spike),
                  qemu_sha256=digest(args.qemu), system_config_sha256=digest(args.system_config),
                  source_sha256={str(p.relative_to(REPO)): digest(p) for p in sources})
    try:
        for dies in (4, 8):
            child = work / f'{dies}die'
            child.mkdir()
            result['cases'][f'{dies}die'] = case(child, args, dies)
            print(f'{dies}die: {len(result["cases"][f"{dies}die"]["checks"])} checks PASS', flush=True)
        result['passed'] = True
    finally:
        (work / 'results.json').write_text(json.dumps(result, indent=2) + '\n')
        print('Evidence:', work, flush=True)


if __name__ == '__main__':
    main()
