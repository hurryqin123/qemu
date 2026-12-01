#!/usr/bin/env python3
"""Install the opt-in shared-DDR adapter in a P6 build_source snapshot only."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil

HERE = Path(__file__).resolve().parent


def patch_spike(text):
    """Generate the adapter from a clean baseline without filesystem writes."""
    native = 'make_mems(const std::vector<mem_cfg_t> &layout, int ddr0_fd, int ddr1_fd)' in text
    replacements = [
        ('#include <vector>\n', '#include <vector>\n#include "spike_shared_memory.h"\n'),
        ('new mem_t(cfg.get_size())', 'p6_make_memory(cfg)'),
    ]
    replacements.extend([
        ('  option_parser_t parser;',
         '  option_parser_t parser;\n'
         '  parser.option(0, "p6-shared-ddr", 1, p6_add_shared_region);'),
        (('      make_mems(cfg.mem_layout, ddr0_fd, ddr1_fd);' if native else
          '      make_mems(cfg.mem_layout);'),
         ('      (p6_validate_shared_regions(cfg), make_mems(cfg.mem_layout, ddr0_fd, ddr1_fd));'
          if native else '      (p6_validate_shared_regions(cfg), make_mems(cfg.mem_layout));')),
    ])
    for old, new in replacements:
        if text.count(old) != 1:
            raise ValueError(f'baseline mismatch/already patched: {old!r}')
        text = text.replace(old, new)
    return text


def apply(work):
    work = work.resolve()
    manifest = work / 'source.json'
    if not manifest.is_file() or not (work / 'smart_model.tar').is_file():
        raise ValueError('requires an isolated build_source.py snapshot')
    meta = json.loads(manifest.read_text())
    source = work / 'source/riscv-isa-sim'
    original_repo = Path(meta['simulator']['source']).resolve()
    if original_repo == source or original_repo in source.parents or (source / '.git').exists():
        raise ValueError('refusing to modify original simulator repository')
    spike = source / 'spike_main/spike.cc'
    text = patch_spike(spike.read_text())
    header = HERE / 'spike_shared_memory.h'
    record = dict(scope='local-P6-shared-DDR-only',
                  base_source=meta['simulator'],
                  spike_cc_before=hashlib.sha256(spike.read_bytes()).hexdigest(),
                  spike_cc_after=hashlib.sha256(text.encode()).hexdigest(),
                  header_sha256=hashlib.sha256(header.read_bytes()).hexdigest(),
                  installer_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest())
    spike.write_text(text)
    shutil.copyfile(header, spike.parent / header.name)
    (work / 'p6-adapter.json').write_text(json.dumps(record, indent=2) + '\n')


if __name__ == '__main__':
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--work', type=Path, required=True)
    args = ap.parse_args()
    apply(args.work)
