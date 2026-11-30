#!/usr/bin/env python3
"""Install/reinstall the explicit PCIe proxy on a pinned dispatcher snapshot."""
import argparse
import hashlib
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent


def digest(data):
    return hashlib.sha256(data).hexdigest()


def apply(work):
    work = work.resolve()
    meta = json.loads((work / 'source.json').read_text())
    source = work / 'source/riscv-isa-sim'
    original = Path(meta['simulator']['source']).resolve()
    if original == source or original in source.parents or (source / '.git').exists():
        raise ValueError('requires an isolated P6 snapshot')
    dispatch = json.loads((work / 'p6-dispatch-adapter.json').read_text())
    record_path = work / 'p6-pcie-adapter.json'
    previous = json.loads(record_path.read_text()) if record_path.exists() else None
    for name, expected in dispatch['installed_sha256'].items():
        if name != 'spike_main/spike.cc' and digest((source / name).read_bytes()) != expected:
            raise ValueError(f'dispatcher input changed: {name}')
    for name, expected in (previous or dispatch)['installed_sha256'].items():
        if digest((source / name).read_bytes()) != expected:
            raise ValueError(f'refusing to overwrite local edits: {name}')
    spike = source / 'spike_main/spike.cc'
    # Preserve exact dispatcher input, so future updates are reproducible.
    baseline_path = work / 'p6-pcie-spike-baseline.cc'
    baseline = baseline_path.read_text() if previous else spike.read_text()
    if digest(baseline.encode()) != dispatch['installed_sha256']['spike_main/spike.cc']:
        raise ValueError('dispatcher baseline mismatch')
    replacements = [
        ('#include "spike_shared_memory.h"',
         '#include "spike_shared_memory.h"\n#include "spike_pcie_proxy.h"'),
        ('  option_parser_t parser;', '  option_parser_t parser;\n'
         '  parser.option(0, "p6-pcie-proxy", 0,\n'
         '    [&](const char *) { p6_pcie_proxy_enabled = true; });'),
        ('  // 2025.1.11', '  p6_install_pcie_proxy(s, mems);\n\n  // 2025.1.11'),
    ]
    text = baseline
    for old, new in replacements:
        if text.count(old) != 1:
            raise ValueError(f'baseline mismatch: {old}')
        text = text.replace(old, new)
    files = {'spike_main/spike.cc': text,
             'spike_main/spike_pcie_proxy.h': (HERE / 'spike_pcie_proxy.h').read_text()}
    if not previous:
        baseline_path.write_text(baseline)
    for name, value in files.items():
        (source / name).write_text(value)
    record_path.write_text(json.dumps(dict(
        scope='local-P6-opt-in-PCIe-SYS_PA-proxy', base_source=meta['simulator'],
        installed_sha256={name: digest(value.encode()) for name, value in files.items()},
        installer_sha256=digest(Path(__file__).read_bytes())), indent=2) + '\n')


if __name__ == '__main__':
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--work', type=Path, required=True)
    apply(ap.parse_args().work)
