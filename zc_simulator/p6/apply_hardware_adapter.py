#!/usr/bin/env python3
"""Install P6 hardware transport only in a verified, isolated source snapshot."""
import argparse
import hashlib
import json
from pathlib import Path
import tarfile

from format_spike import format_files

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]

def digest(data):
    return hashlib.sha256(data).hexdigest()


def generate(files):
    files = dict(files)
    native = 'ZC_P1_MAILBOX_FD' in files['riscv/mbox.cc']
    def replace(name, old, new):
        if files[name].count(old) != 1:
            raise ValueError('hardware baseline mismatch: ' + name + ': ' + old)
        files[name] = files[name].replace(old, new)
    replace('riscv/devices.h', '  reg_t size() override { return SM_MAILBOX_SIZE; }',
            '  reg_t size() override { return SM_MAILBOX_SIZE; }\n'
            + ('  void p6_native_tick(reg_t ticks);\n' if native else
               '  void tick(reg_t ticks) override;\n') +
            '  uint32_t p6_seen[8]{};\n'
            '  uint32_t p6_irq_seen = 0;')
    replace('riscv/mbox.cc', '#include "sm_dispatch.h"',
            '#include "sm_dispatch.h"\n#include "zc-p6-peripheral.h"')
    helper = '''
static uint8_t *p6_peripheral(simif_t *sim) {
  if (!p6_dispatch_v2_enabled) return nullptr;
  auto p = reinterpret_cast<uint8_t *>(sim->addr_to_mem(P6P_ADDRESS));
  return p && p6p_get(p, 0) == P6P_MAGIC ? p : nullptr;
}

void mailbox_t::tick(reg_t) {
  auto p = p6_peripheral(sim);
  if (!p) return;
  for (unsigned chip = 0; chip < sim->get_cfg().chip_num; ++chip)
    for (unsigned die = 0; die < sim->get_cfg().die_num; ++die) {
      unsigned index = chip * 4 + die;
      uint32_t gen = p6p_get(p, 16 + index * 4);
      if (gen == p6_seen[index]) continue;
      p6_seen[index] = gen;
      for (unsigned bank = 0; bank < SM_MAILBOX_BANKS; ++bank)
        for (unsigned ch = 0; ch < SM_MAILBOX_MAX_CHANNELS; ++ch)
          update_channel_irq(chip, die, bank, ch);
    }
  uint32_t gen = p6p_get(p, P6P_IRQ_SEQUENCE);
  if (gen != p6_irq_seen) {
    p6_irq_seen = gen;
    for (unsigned chip = 0; chip < sim->get_cfg().chip_num; ++chip) {
      unsigned eps = p6p_get(p, 8 + chip * 4);
      bool level = ((eps & 1) && p6p_get(p, P6P_IRQ_LEVEL)) ||
                   ((eps & 2) && p6p_get(p, P6P_IRQ_LEVEL + 4));
      auto it = sim->get_harts().find(sim->get_cfg().trans_hartid(chip, 0, 1));
      if (it != sim->get_harts().end()) it->second->eclic_set_pending(60, level);
    }
  }
}
'''
    if native:
        replace('riscv/mbox.cc', 'void mailbox_t::tick(reg_t cycles) {',
                'void mailbox_t::p6_native_tick(reg_t cycles) {')
        helper = helper.replace('void mailbox_t::tick(reg_t) {',
            'void mailbox_t::tick(reg_t cycles) {\n'
            '  if (!p6_dispatch_v2_enabled) { p6_native_tick(cycles); return; }')
    files['riscv/mbox.cc'] += helper
    for op, typ, write in [('load', 'uint8_t *', 'false'), ('store', 'const uint8_t *', 'true')]:
        sig = (f'bool mailbox_t::{op}_die(unsigned chip, unsigned die, reg_t addr, size_t len,')
        start = files['riscv/mbox.cc'].index(sig)
        offset = files['riscv/mbox.cc'].index('{', start) + 1
        body = f'''
  if (auto p = p6_peripheral(sim)) {{
    if (chip >= sim->get_cfg().chip_num || die >= sim->get_cfg().die_num) return false;
    bool ok = p6p_mailbox(p, chip * 4 + die, SM_MAILBOX_BASE + addr, len,
                          const_cast<uint8_t *>(bytes), {write});
    if (ok && {write}) tick(0);
    return ok;
  }}
'''
        files['riscv/mbox.cc'] = files['riscv/mbox.cc'][:offset] + body + files['riscv/mbox.cc'][offset:]
    replace('riscv/mbox.cc', 'mailbox_t::mailbox_t(simif_t *sim)',
            'static uint8_t *p6_peripheral(simif_t *sim);\n\nmailbox_t::mailbox_t(simif_t *sim)')
    old = '''  const bool asserted = (selected[bank].intstatus & (1u << channel)) != 0 &&
                        (selected[bank].inten & (1u << channel)) != 0;'''
    new = '''  bool asserted = (selected[bank].intstatus & (1u << channel)) != 0 &&
                  (selected[bank].inten & (1u << channel)) != 0;
  if (auto p = p6_peripheral(sim)) {
    unsigned off = P6P_MAILBOX + (chip * 4 + die) * P6P_DIE_SIZE + bank * 0x68;
    asserted = (p6p_get(p, off) & p6p_get(p, off + 4) & (1u << channel)) != 0;
  }'''
    if native:
        old = '  const bool asserted = (pending & enabled & (1u << channel)) != 0;'
        new = new.replace('bool asserted = (selected[bank].intstatus & (1u << channel)) != 0 &&\n'
                          '                  (selected[bank].inten & (1u << channel)) != 0;',
                          'bool asserted = (pending & enabled & (1u << channel)) != 0;')
    replace('riscv/mbox.cc', old, new)
    replace('riscv/sim.cc', '#include "smart.h"',
            '#include "smart.h"\n#include "sm_dispatch.h"\n#include "spike_hardware_proxy.h"')
    replace('riscv/sim.cc', '  for (size_t i = 0; i < n; i++) {',
            '  for (size_t i = 0; i < n; i++) {\n'
            '    if (p6_dispatch_v2_enabled && procs[0]->sm_main->Mailbox)\n'
            '      procs[0]->sm_main->Mailbox->tick(0);')
    replace('riscv/sim.cc', 'char *sim_t::addr_to_mem(reg_t paddr) {',
            'char *sim_t::addr_to_mem(reg_t paddr) {\n'
            '  if (p6_dispatch_v2_enabled && p6_register_address(paddr)) return nullptr;')
    replace('riscv/mmu.cc', '#include "spike_mailbox_mmio.h"',
            '#include "spike_mailbox_mmio.h"\n#include "spike_hardware_proxy.h"')
    for op, typ, write in [('load', 'uint8_t *', 'false'), ('store', 'const uint8_t *', 'true')]:
        sig = f'bool mmu_t::mmio_{op}(reg_t paddr, size_t len, {typ}bytes) {{'
        replace('riscv/mmu.cc', sig, sig + f'''
  if (p6_dispatch_v2_enabled && proc && p6_register_address(paddr)) {{
    if (!mmio_ok(paddr, {op.upper()})) return false;
    return p6_register_access(proc, paddr, len, const_cast<uint8_t *>(bytes), {write});
  }}''')
    replace('riscv/spike_mailbox_mmio.h', '  return local >= SM_MAILBOX_BASE',
            '  return !(address >> 44) && local >= SM_MAILBOX_BASE')
    files['riscv/spike_hardware_proxy.h'] = (HERE / 'spike_hardware_proxy.h').read_text()
    files['riscv/zc-p6-peripheral.h'] = (REPO / 'include/hw/misc/zc-p6-peripheral.h').read_text()
    return files


def apply(work):
    work = work.resolve()
    source = work / 'source/riscv-isa-sim'
    meta = json.loads((work / 'source.json').read_text())
    original = Path(meta['simulator']['source']).resolve()
    if source == original or original in source.parents or (source / '.git').exists():
        raise ValueError('requires an isolated snapshot')
    if digest((work / 'simulator.tar').read_bytes()) != meta['simulator']['archive_sha256']:
        raise ValueError('pinned archive hash mismatch')
    record = work / 'p6-hardware-adapter.json'
    previous = json.loads(record.read_text()) if record.exists() else None
    expected = {}
    for name in ('p6-dispatch-adapter.json', 'p6-pcie-adapter.json',
                 'p6-mailbox-adapter.json', 'p6-legacy-completion-adapter.json'):
        expected.update(json.loads((work / name).read_text())['installed_sha256'])
    # On liard the final hardware layer also owns the formatted output of every
    # earlier adapter. Keep their unformatted inputs for reproducible reapply.
    native = 'ZC_P1_MAILBOX_FD' in (source / 'riscv/mbox.cc').read_text()
    names = ['riscv/devices.h', 'riscv/mbox.cc', 'riscv/mmu.cc',
             'riscv/sim.cc', 'riscv/spike_mailbox_mmio.h']
    if native:
        expected['spike_main/spike_shared_memory.h'] = json.loads(
            (work / 'p6-adapter.json').read_text())['header_sha256']
        names = list(dict.fromkeys([*names, *expected]))
    if previous:
        expected.update(previous['installed_sha256'])
    for name, value in expected.items():
        if digest((source / name).read_bytes()) != value:
            raise ValueError('refusing to overwrite local edits: ' + name)
    baseline = {}
    for name in names:
        path = work / ('p6-hardware-baseline-' + name.replace('/', '_'))
        saved = previous and name in previous['baseline_sha256']
        baseline[name] = path.read_text() if saved else (source / name).read_text()
        if saved and digest(baseline[name].encode()) != previous['baseline_sha256'][name]:
            raise ValueError('hardware baseline modified: ' + name)
    with tarfile.open(work / 'simulator.tar') as archive:
        if baseline['riscv/sim.cc'] != archive.extractfile('riscv-isa-sim/riscv/sim.cc').read().decode():
            raise ValueError('unexpected sim.cc baseline')
    files = generate(baseline)
    formatting = {}
    if native:
        with tarfile.open(work / 'simulator.tar') as archive:
            config = archive.extractfile('.clang-format').read()
        files, version = format_files(files, config)
        formatting = dict(clang_format_version=version,
                          clang_format_config_sha256=digest(config))
    for name in files:
        target = source / name
        if not previous and name not in baseline and target.exists() and target.read_text() != files[name]:
            raise ValueError('new helper already exists: ' + name)
    for name, value in baseline.items():
        if not previous or name not in previous['baseline_sha256']:
            (work / ('p6-hardware-baseline-' + name.replace('/', '_'))).write_text(value)
    for name, value in files.items():
        (source / name).write_text(value)
    record.write_text(json.dumps(dict(scope='local-P6-hardware-register-transport',
        base_source=meta['simulator'],
        baseline_sha256={n:digest(v.encode()) for n,v in baseline.items()},
        installed_sha256={n:digest(v.encode()) for n,v in files.items()},
        installer_sha256=digest(Path(__file__).read_bytes()),
        formatter_sha256=digest((HERE / 'format_spike.py').read_bytes()),
        **formatting), indent=2) + '\n')

if __name__ == '__main__':
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--work', type=Path, required=True)
    apply(ap.parse_args().work)
