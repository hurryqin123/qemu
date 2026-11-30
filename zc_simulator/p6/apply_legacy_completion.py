#!/usr/bin/env python3
"""Layer old BIN completion support on the isolated P6 mailbox adapter."""
import argparse
import hashlib
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent


def digest(data):
    return hashlib.sha256(data).hexdigest()


def apply(work):
    work = work.resolve()
    source = work / 'source/riscv-isa-sim'
    meta = json.loads((work / 'source.json').read_text())
    original = Path(meta['simulator']['source']).resolve()
    if source == original or original in source.parents or (source / '.git').exists():
        raise ValueError('requires an isolated P6 snapshot')
    record = work / 'p6-legacy-completion-adapter.json'
    previous = json.loads(record.read_text()) if record.exists() else None
    prior = json.loads((work / 'p6-mailbox-adapter.json').read_text())
    for name, expected in (previous or prior)['installed_sha256'].items():
        if digest((source / name).read_bytes()) != expected:
            raise ValueError('refusing to overwrite local edits: ' + name)
    baseline_path = work / 'p6-legacy-completion-mmu-baseline.cc'
    baseline = baseline_path.read_text() if previous else (source / 'riscv/mmu.cc').read_text()
    if digest(baseline.encode()) != prior['installed_sha256']['riscv/mmu.cc']:
        raise ValueError('mailbox MMU baseline mismatch')
    replacements = [('#include "p6_dispatch_abi.h"',
                     '#include "p6_dispatch_abi.h"\n#include "spike_legacy_completion.h"'),
        ('bool mmu_t::mmio_store(reg_t paddr, size_t len, const uint8_t *bytes) {',
         '''bool mmu_t::mmio_store(reg_t paddr, size_t len, const uint8_t *bytes) {
  if (p6_dispatch_v2_enabled && paddr >= SM_DISPATCH_BASE + 0x10 &&
      paddr < SM_DISPATCH_BASE + 0x10 + 256 * 4) {
    if (!mmio_ok(paddr, STORE)) return false;
    return p6_legacy_completion(proc, paddr, len, bytes);
  }''')]
    text = baseline
    for old, new in replacements:
        if text.count(old) != 1:
            raise ValueError('MMU baseline mismatch')
        text = text.replace(old, new)
    files = {'riscv/mmu.cc': text,
             'riscv/spike_legacy_completion.h': (HERE / 'spike_legacy_completion.h').read_text()}
    vector_baseline = work / 'p6-legacy-completion-processor-baseline.cc'
    processor = source / 'riscv/processor.cc'
    original_processor = vector_baseline.read_text() if vector_baseline.exists() else processor.read_text()
    if previous and 'riscv/processor.cc' not in previous['installed_sha256'] and \
            vector_baseline.exists() and processor.read_text() != original_processor:
        raise ValueError('refusing to overwrite processor edits')
    old = '  const reg_t slot_addr = mtvt + irq * slot_size;'
    new = old + '''
  if (p6_dispatch_v2_enabled) {
    // Read through the issuing hart's address translation. A local DDR1
    // vector table is backed by this hart's die, not a bus-level MMIO alias.
    try {
      return slot_size == 4 ? mmu->load<uint32_t>(slot_addr)
                            : mmu->load<uint64_t>(slot_addr);
    } catch (const trap_t &) {
      return state.mtvec->read() & ~(reg_t)1;
    }
  }'''
    if original_processor.count(old) != 1:
        raise ValueError('processor vector baseline mismatch')
    files['riscv/processor.cc'] = original_processor.replace(
        '#include "smart.h"', '#include "smart.h"\n#include "sm_dispatch.h"').replace(old, new)
    if not previous:
        baseline_path.write_text(baseline)
    if not vector_baseline.exists():
        vector_baseline.write_text(original_processor)
    for name, value in files.items():
        (source / name).write_text(value)
    record.write_text(json.dumps(dict(scope='local-P6-old-BIN-completion',
        installed_sha256={name: digest(value.encode()) for name, value in files.items()},
        installer_sha256=digest(Path(__file__).read_bytes())), indent=2) + '\n')


if __name__ == '__main__':
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--work', type=Path, required=True)
    apply(ap.parse_args().work)
