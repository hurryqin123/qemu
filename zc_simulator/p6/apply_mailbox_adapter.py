#!/usr/bin/env python3
"""Install per-die mailbox routing only in a pinned local P6 Spike snapshot.

Runtime selection follows --p6-dispatch-v2. The non-v2 mailbox remains legacy.
Install after dispatcher and, when used, the PCIe adapter.
"""
import argparse
import hashlib
import json
from pathlib import Path
import tarfile

HERE = Path(__file__).resolve().parent


def digest(data):
    return hashlib.sha256(data).hexdigest()


def generate(baselines):
    files = dict(baselines)
    native = 'ZC_P1_MAILBOX_FD' in files['riscv/mbox.cc']

    def replace(name, old, new):
        if files[name].count(old) != 1:
            raise ValueError(f'mailbox baseline mismatch: {name}: {old!r}')
        files[name] = files[name].replace(old, new)

    replace('riscv/devices.h', '  explicit mailbox_t(simif_t *sim);',
            '  explicit mailbox_t(simif_t *sim);\n'
            '  bool load_die(unsigned chip, unsigned die, reg_t addr, size_t len,\n'
            '                uint8_t *bytes);\n'
            '  bool store_die(unsigned chip, unsigned die, reg_t addr, size_t len,\n'
            '                 const uint8_t *bytes);')
    replace('riscv/devices.h', '  mailbox_bank_t banks[SM_MAILBOX_BANKS]{};',
            '  mailbox_bank_t banks[SM_MAILBOX_BANKS]{};\n'
            '  std::vector<mailbox_bank_t> p6_banks;\n'
            '  mailbox_bank_t *bankset(unsigned chip, unsigned die);')
    replace('riscv/devices.h', '  void trigger_channel(unsigned bank, unsigned channel);',
            '  void trigger_channel(unsigned chip, unsigned die, unsigned bank,\n'
            '                       unsigned channel);')
    replace('riscv/devices.h', '  void update_channel_irq(unsigned bank, unsigned channel);',
            '  void update_channel_irq(unsigned chip, unsigned die, unsigned bank,\n'
            '                          unsigned channel);')
    replace('riscv/mbox.cc', '#include "simif.h"',
            '#include "simif.h"\n#include "sm_dispatch.h"')
    constructor = '''mailbox_t::mailbox_t(simif_t *sim) : sim(sim) {
  if (p6_dispatch_v2_enabled)
    p6_banks.resize(sim->get_cfg().chip_num * sim->get_cfg().die_num *
                    SM_MAILBOX_BANKS);
'''
    bankset = '''
mailbox_t::mailbox_bank_t *mailbox_t::bankset(unsigned chip, unsigned die) {
  if (!p6_dispatch_v2_enabled)
    return chip == 0 && die == 0 ? banks : nullptr;
  if (chip >= sim->get_cfg().chip_num || die >= sim->get_cfg().die_num)
    return nullptr;
  return p6_banks.data() +
         (chip * sim->get_cfg().die_num + die) * SM_MAILBOX_BANKS;
}'''
    if native:
        # Preserve the native single-die shared mailbox; P6 owns separate banks.
        replace('riscv/mbox.cc', 'mailbox_t::mailbox_t(simif_t *sim) : sim(sim) {',
                constructor + '  if (p6_dispatch_v2_enabled) return;')
        files['riscv/mbox.cc'] += '\n' + bankset + '\n'
        replace('riscv/mbox.cc', 'void mailbox_t::tick(reg_t cycles) {',
                'void mailbox_t::tick(reg_t cycles) {\n'
                '  const unsigned chip = 0, die = 0;')
    else:
        replace('riscv/mbox.cc', 'mailbox_t::mailbox_t(simif_t *sim) : sim(sim) {}',
                constructor + '}\n' + bankset)
    replace('riscv/mbox.cc',
            'bool mailbox_t::load(reg_t addr, size_t len, uint8_t *bytes) {',
            '''bool mailbox_t::load(reg_t addr, size_t len, uint8_t *bytes) {
  return load_die(0, 0, addr, len, bytes);
}

bool mailbox_t::load_die(unsigned chip, unsigned die, reg_t addr, size_t len,
                         uint8_t *bytes) {''')
    replace('riscv/mbox.cc',
            'bool mailbox_t::store(reg_t addr, size_t len, const uint8_t *bytes) {',
            '''bool mailbox_t::store(reg_t addr, size_t len, const uint8_t *bytes) {
  return store_die(0, 0, addr, len, bytes);
}

bool mailbox_t::store_die(unsigned chip, unsigned die, reg_t addr, size_t len,
                          const uint8_t *bytes) {''')
    for old in ('  const auto &regs = banks[bank];', '  auto &regs = banks[bank];'):
        replace('riscv/mbox.cc', old,
                '  auto *selected = bankset(chip, die);\n'
                '  if (!selected)\n    return false;\n' + old.replace('banks[bank]', 'selected[bank]'))
    files['riscv/mbox.cc'] = files['riscv/mbox.cc'].replace(
        'update_channel_irq(bank, ch);', 'update_channel_irq(chip, die, bank, ch);')
    replace('riscv/mbox.cc', '        trigger_channel(bank, ch);',
            '        trigger_channel(chip, die, bank, ch);')
    replace('riscv/mbox.cc',
            'void mailbox_t::trigger_channel(unsigned bank, unsigned channel) {',
            'void mailbox_t::trigger_channel(unsigned chip, unsigned die, unsigned bank,\n'
            '                                 unsigned channel) {')
    replace('riscv/mbox.cc',
            '  banks[bank].intstatus |= (1u << channel);\n  update_channel_irq(bank, channel);',
            '  auto *selected = bankset(chip, die);\n'
            '  if (!selected)\n    return;\n'
            '  selected[bank].intstatus |= (1u << channel);\n'
            '  update_channel_irq(chip, die, bank, channel);')
    replace('riscv/mbox.cc',
            'void mailbox_t::update_channel_irq(unsigned bank, unsigned channel) {',
            'void mailbox_t::update_channel_irq(unsigned chip, unsigned die, unsigned bank,\n'
            '                                    unsigned channel) {')
    replace('riscv/mbox.cc', 'sim->get_cfg().trans_hartid(0, 0, target_core_ids[bank]);',
            'sim->get_cfg().trans_hartid(chip, die, target_core_ids[bank]);')
    if native:
        replace('riscv/mbox.cc', '  const uint32_t pending =',
                '  auto *selected = bankset(chip, die);\n'
                '  if (!selected) return;\n  const uint32_t pending =')
        # The shared branch remains byte-for-byte native; local banks are per die.
        files['riscv/mbox.cc'] = files['riscv/mbox.cc'].replace(
            ': banks[bank].intstatus;', ': selected[bank].intstatus;').replace(
            ': banks[bank].inten;', ': selected[bank].inten;')
    else:
        replace('riscv/mbox.cc', '  const bool asserted = (banks[bank].intstatus & (1u << channel)) != 0 &&\n'
            '                        (banks[bank].inten & (1u << channel)) != 0;',
            '  auto *selected = bankset(chip, die);\n'
            '  if (!selected)\n    return;\n'
            '  const bool asserted = (selected[bank].intstatus & (1u << channel)) != 0 &&\n'
            '                        (selected[bank].inten & (1u << channel)) != 0;')
    replace('riscv/mmu.cc', '#include "decode_macros.h"',
            '#include "decode_macros.h"\n#include "spike_mailbox_mmio.h"')
    for operation in ('load', 'store'):
        bytes_type = 'uint8_t *' if operation == 'load' else 'const uint8_t *'
        signature = f'bool mmu_t::mmio_{operation}(reg_t paddr, size_t len, {bytes_type}bytes) {{'
        replace('riscv/mmu.cc', signature, signature + '\n' +
                '  if (p6_dispatch_v2_enabled && proc && p6_mailbox_address(paddr)) {\n'
                f'    if (!mmio_ok(paddr, {operation.upper()}))\n      return false;\n'
                '    return p6_mailbox_mmio(proc, paddr, len,\n'
                f'                           const_cast<uint8_t *>(bytes), {str(operation == "store").lower()});\n'
                '  }')
    files['riscv/spike_mailbox_mmio.h'] = (HERE / 'spike_mailbox_mmio.h').read_text()
    return files


def apply(work):
    work = work.resolve()
    meta = json.loads((work / 'source.json').read_text())
    source = work / 'source/riscv-isa-sim'
    original = Path(meta['simulator']['source']).resolve()
    if original == source or original in source.parents or (source / '.git').exists():
        raise ValueError('requires an isolated build_source.py snapshot')
    if digest((work / 'simulator.tar').read_bytes()) != meta['simulator']['archive_sha256']:
        raise ValueError('pinned source archive hash mismatch')
    dispatch = json.loads((work / 'p6-dispatch-adapter.json').read_text())
    record_path = work / 'p6-mailbox-adapter.json'
    previous = json.loads(record_path.read_text()) if record_path.exists() else None
    owned = (previous or {}).get('installed_sha256', {})
    # Earlier adapters retain ownership of their files. Only mmu.cc is layered.
    for record in ('p6-dispatch-adapter.json', 'p6-pcie-adapter.json'):
        path = work / record
        if not path.exists():
            continue
        for name, expected in json.loads(path.read_text())['installed_sha256'].items():
            if name in owned or (record.startswith('p6-dispatch') and
                                name == 'spike_main/spike.cc' and
                                (work / 'p6-pcie-adapter.json').exists()):
                continue
            if digest((source / name).read_bytes()) != expected:
                raise ValueError(f'prior adapter input changed: {name}')
    for name, expected in owned.items():
        if digest((source / name).read_bytes()) != expected:
            raise ValueError(f'refusing to overwrite local edits: {name}')
    with tarfile.open(work / 'simulator.tar') as archive:
        baseline = {name: archive.extractfile('riscv-isa-sim/' + name).read().decode()
                    for name in ('riscv/devices.h', 'riscv/mbox.cc')}
    for name, value in baseline.items():
        if not previous and (source / name).read_text() != value:
            raise ValueError(f'refusing to overwrite local edits: {name}')
    mmu_baseline = work / 'p6-mailbox-mmu-baseline.cc'
    baseline['riscv/mmu.cc'] = mmu_baseline.read_text() if previous else (source / 'riscv/mmu.cc').read_text()
    if digest(baseline['riscv/mmu.cc'].encode()) != dispatch['installed_sha256']['riscv/mmu.cc']:
        raise ValueError('dispatcher MMU baseline mismatch')
    files = generate(baseline)
    header = source / 'riscv/spike_mailbox_mmio.h'
    if not previous and header.exists() and header.read_text() != files['riscv/spike_mailbox_mmio.h']:
        raise ValueError('refusing to overwrite mailbox helper local edits')
    # Validate all inputs before changing the snapshot.
    if not previous:
        mmu_baseline.write_text(baseline['riscv/mmu.cc'])
    for name, value in files.items():
        (source / name).write_text(value)
    record_path.write_text(json.dumps(dict(
        scope='local-P6-dispatch-v2-per-die-mailbox', base_source=meta['simulator'],
        installed_sha256={name: digest(value.encode()) for name, value in files.items()},
        installer_sha256=digest(Path(__file__).read_bytes())), indent=2) + '\n')


if __name__ == '__main__':
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--work', type=Path, required=True)
    apply(ap.parse_args().work)
