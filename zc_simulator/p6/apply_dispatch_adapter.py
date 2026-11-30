#!/usr/bin/env python3
"""Install opt-in dispatcher v2 in an isolated shared-DDR Spike snapshot."""
import argparse
import hashlib
import json
from pathlib import Path
import tarfile

from apply_spike_adapter import patch_spike

HERE = Path(__file__).resolve().parent


def digest(data):
    return hashlib.sha256(data).hexdigest()


def apply(work):
    work = work.resolve()
    meta = json.loads((work / 'source.json').read_text())
    shared = json.loads((work / 'p6-adapter.json').read_text())
    source = work / 'source/riscv-isa-sim'
    original = Path(meta['simulator']['source']).resolve()
    if original == source or original in source.parents or (source / '.git').exists():
        raise ValueError('requires an isolated build_source.py snapshot')
    record_path = work / 'p6-dispatch-adapter.json'
    previous = json.loads(record_path.read_text()) if record_path.exists() else None
    if digest((work / 'simulator.tar').read_bytes()) != meta['simulator']['archive_sha256']:
        raise ValueError('pinned source archive hash mismatch')
    # Generate every edit from the pinned archive, validate everything before writes.
    with tarfile.open(work / 'simulator.tar') as archive:
        baselines = {name: archive.extractfile('riscv-isa-sim/' + name).read().decode()
                     for name in ('smart/sm_dispatch.h', 'smart/sm_dispatch.cc',
                                  'riscv/mmu.cc', 'spike_main/spike.cc')}
    files = dict(baselines)
    spike_path = source / 'spike_main/spike.cc'
    if previous:
        for name, expected in previous['installed_sha256'].items():
            if digest((source / name).read_bytes()) != expected:
                raise ValueError(f'refusing to overwrite local edits: {name}')
    spike = patch_spike(files['spike_main/spike.cc'])
    if digest(spike.encode()) != shared['spike_cc_after']:
        raise ValueError('shared-DDR baseline mismatch')
    if not previous and spike_path.read_text() != spike:
        raise ValueError('refusing to overwrite spike.cc local edits')
    if digest((source / 'spike_main/spike_shared_memory.h').read_bytes()) != shared['header_sha256']:
        raise ValueError('shared-DDR header mismatch')
    files['spike_main/spike.cc'] = spike

    def replace(name, old, new):
        if files[name].count(old) != 1:
            raise ValueError(f'baseline mismatch: {name}: {old!r}')
        files[name] = files[name].replace(old, new)

    replace('smart/sm_dispatch.h', 'class sim_t;',
            'extern bool p6_dispatch_v2_enabled;\nclass sim_t;')
    replace('smart/sm_dispatch.h', '  bool order_version;',
            '  std::vector<U64> p6_stacks;\n'
            '  std::vector<U32> p6_generations;\n'
            '  U64 p6_done = 0;\n  U32 p6_error = 0;\n'
            '  bool p6_load(reg_t addr, size_t len, uint8_t *bytes);\n'
            '  bool order_version;')
    replace('smart/sm_dispatch.h', '  void dispatch(int idx);',
            '  void dispatch(int idx);\n'
            '  bool p6_store(processor_t *caller, reg_t addr, size_t len,\n'
            '                const uint8_t *bytes);')
    replace('smart/sm_dispatch.cc', '#include <stdio.h>',
            '#include <stdio.h>\n#include "p6_dispatch_abi.h"\n'
            '#include "spike_dispatch_v2.inc"')
    replace('smart/sm_dispatch.cc', '  order_version = false;',
            '  order_version = false;\n'
            '  p6_stacks.resize(total_cores, 0);\n'
            '  p6_generations.resize(total_cores, 0);')
    replace('smart/sm_dispatch.cc', '  int core_id = 0;',
            '  if (p6_dispatch_v2_enabled)\n'
            '    for (unsigned chip = 0; chip < sim->get_cfg().chip_num; ++chip)\n'
            '      for (unsigned die = 0; die < sim->get_cfg().die_num; ++die)\n'
            '        sim->get_harts().at(sim->get_cfg().trans_hartid(chip, die, 0))\n'
            '            ->sm_main = sm;\n'
            '  int core_id = 0;')
    replace('smart/sm_dispatch.cc', '          Exit_codes[core_id] = p->sm_exit_code;',
            '          Exit_codes[core_id] = p->sm_exit_code;\n'
            '          if (p6_dispatch_v2_enabled)\n'
            '            p6_done |= U64(1) << core_id;')
    replace('smart/sm_dispatch.cc', '  int task_id = order_version ? 0 : idx;',
            '  int task_id = p6_dispatch_v2_enabled ? idx : (order_version ? 0 : idx);')
    replace('smart/sm_dispatch.cc', '  U64 sp0 = SM_NPU_DBG_END - idx * 0x4000;',
            '  U64 sp0 = p6_dispatch_v2_enabled ? p6_stacks[idx]\n'
            '                                      : SM_NPU_DBG_END - idx * 0x4000;')
    replace('smart/sm_dispatch.cc',
            'bool sm_dispatch_t::load(reg_t addr, size_t len, uint8_t *bytes) {',
            'bool sm_dispatch_t::load(reg_t addr, size_t len, uint8_t *bytes) {\n'
            '  if (p6_dispatch_v2_enabled)\n    return p6_load(addr, len, bytes);')
    replace('smart/sm_dispatch.cc',
            'bool sm_dispatch_t::store(reg_t addr, size_t len, const uint8_t *bytes) {',
            'bool sm_dispatch_t::store(reg_t addr, size_t len, const uint8_t *bytes) {\n'
            '  if (p6_dispatch_v2_enabled)\n'
            '    return p6_store(nullptr, addr, len, bytes);')
    replace('riscv/mmu.cc', '#include "simif.h"',
            '#include "simif.h"\n#include "smart.h"\n'
            '#include "sm_dispatch.h"\n#include "p6_dispatch_abi.h"')
    replace('riscv/mmu.cc',
            '  return mmio(paddr, len, const_cast<uint8_t *>(bytes), STORE);',
            '  if (p6_dispatch_v2_enabled && proc && proc->sm_main &&\n'
            '      paddr >= SM_DISPATCH_BASE + P6D_BASE &&\n'
            '      paddr < SM_DISPATCH_BASE + P6D_END) {\n'
            '    if (!mmio_ok(paddr, STORE))\n      return false;\n'
            '    return proc->sm_main->Dispatch->p6_store(\n'
            '        proc, paddr - SM_DISPATCH_BASE, len, bytes);\n  }\n'
            '  return mmio(paddr, len, const_cast<uint8_t *>(bytes), STORE);')
    replace('spike_main/spike.cc', '#include "smart.h"',
            '#include "smart.h"\n#include "sm_dispatch.h"')
    replace('spike_main/spike.cc', '  fprintf(stderr, "Host Options:\\n");',
            '  fprintf(stderr, "Host Options:\\n");\n'
            '  fprintf(stderr, "  --p6-dispatch-v2      opt-in P6 24/48-slot dispatcher\\n");\n'
            '  fprintf(stderr, "  --p6-shared-ddr=<base:size:fd>  P6 shared DDR (hex addresses)\\n");')
    replace('spike_main/spike.cc', '  option_parser_t parser;',
            '  option_parser_t parser;\n'
            '  parser.option(0, "p6-dispatch-v2", 0,\n'
            '                [&](const char *) { p6_dispatch_v2_enabled = true; });')
    replace('spike_main/spike.cc',
            '  std::vector<std::pair<reg_t, abstract_mem_t *>> mems =',
            '  // P6 dispatcher topology validation.\n'
            '  if (p6_dispatch_v2_enabled &&\n'
            '      (!cfg.runtime_func || !cfg.sm_glb_en || cfg.chip_id_bw != 2 ||\n'
            '       cfg.die_id_bw != 2 || cfg.hartid_bw != 5 || cfg.die_num != 4 ||\n'
            '       (cfg.chip_num != 1 && cfg.chip_num != 2)))\n'
            '    throw std::runtime_error("P6 dispatcher requires P6 runtime topology");\n'
            '  // End P6 dispatcher validation.\n'
            '  std::vector<std::pair<reg_t, abstract_mem_t *>> mems =')
    for name in ('p6_dispatch_abi.h', 'spike_dispatch_v2.inc'):
        files['smart/' + name] = (HERE / name).read_text()
    if not previous:
        for name in ('smart/sm_dispatch.h', 'smart/sm_dispatch.cc', 'riscv/mmu.cc'):
            if (source / name).read_text() != baselines[name]:
                raise ValueError(f'refusing to overwrite local edits: {name}')
    for name, text in files.items():
        (source / name).write_text(text)
    record = dict(scope='local-P6-opt-in-dispatch-v2', base_source=meta['simulator'],
                  installed_sha256={name: digest(text.encode()) for name, text in files.items()},
                  installer_sha256=digest(Path(__file__).read_bytes()))
    record_path.write_text(json.dumps(record, indent=2) + '\n')


if __name__ == '__main__':
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--work', type=Path, required=True)
    apply(ap.parse_args().work)
