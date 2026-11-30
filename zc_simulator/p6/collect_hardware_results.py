#!/usr/bin/env python3
"""Index completed local hardware regression results and their exact artifacts."""
import argparse
import hashlib
import json
from pathlib import Path

from customer_launch import HERE, REPO, BUILD, save


def digest(path):
    h = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('results', nargs='+', type=Path, help='Completed results.json files')
    ap.add_argument('--output', type=Path, default=HERE / 'evidence/hardware-results.json')
    args = ap.parse_args()
    qemu = REPO / 'build/qemu-system-x86_64'
    spike = BUILD / 'objects/spike'
    artifacts = {str(p): digest(p) for p in (qemu, spike)}
    result = dict(schema=1, passed=True, scope='P6 local hardware registers and customer workflow',
                  qemu_sha256=artifacts[str(qemu)], spike_sha256=artifacts[str(spike)],
                  model_build=str(BUILD.relative_to(REPO)),
                  model_source=json.loads((BUILD / 'source.json').read_text()),
                  runs=[], source_sha256={})
    for path in args.results:
        path = path.resolve()
        data = json.loads(path.read_text())
        if not data.get('passed'):
            raise ValueError('cannot accept failed result: ' + str(path))
        if data.get('qemu_sha256', artifacts[str(qemu)]) != artifacts[str(qemu)]:
            raise ValueError('different QEMU in ' + str(path))
        if data.get('spike_sha256', artifacts[str(spike)]) != artifacts[str(spike)]:
            raise ValueError('different Spike in ' + str(path))
        for name, expected in data.get('sha256', {}).items():
            if Path(name).is_file() and digest(Path(name)) != expected:
                raise ValueError('different artifact ' + name + ' in ' + str(path))
        checks = len(data.get('checks', {}))
        checks += sum(len(case.get('checks', case)) for case in data.get('cases', {}).values())
        result['runs'].append(dict(result=str(path.relative_to(REPO)), sha256=digest(path),
                                   checks=checks,
                                   cp_irq_ack_rounds=len(data.get('jobs', []))))
    sources = set()
    for root in (HERE, HERE / 'linux', HERE / 'customer', HERE / 'runtime',
                 REPO / 'zc_simulator/tools/p6', REPO / 'zc_simulator/cli',
                 REPO / 'zc_simulator/desktop'):
        sources.update(p for p in root.iterdir()
                       if p.is_file() and p.suffix in ('.py', '.c', '.h', '.S', '.ld'))
    sources.update((REPO / 'hw/misc').glob('zc-pcie-p6*'))
    sources.update((REPO / 'include/hw/misc').glob('zc-p6-*'))
    result['source_sha256'] = {str(p.relative_to(REPO)): digest(p) for p in sorted(sources)}
    save(args.output, result)
    print(len(result['runs']), 'passed runs indexed:', args.output)


if __name__ == '__main__':
    main()
