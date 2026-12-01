#!/usr/bin/env python3
"""Build a pinned simulator snapshot locally without modifying legacy runtimes."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess

from model_paths import SIMULATOR_REVISION

REPO = Path(__file__).resolve().parents[2]


def digest(path):
    h = hashlib.sha256()
    with path.open('rb') as f:
        for block in iter(lambda: f.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def git(repo, *args):
    return subprocess.check_output(['git', '-C', str(repo), *args], text=True).strip()


def record_build(work, returncode):
    """Record artifacts of an actual configure/make, including missing hooks."""
    source = work / 'source/riscv-isa-sim'
    spike = work / 'objects/spike'
    data = dict(build_exit_code=returncode, model_integration_ready=False)
    data['p6_shared_ddr_adapter'] = (work / 'p6-adapter.json').is_file()
    data['p6_dispatch_v2_adapter'] = (work / 'p6-dispatch-adapter.json').is_file()
    data['p6_pcie_proxy_adapter'] = (work / 'p6-pcie-adapter.json').is_file()
    data['p6_mailbox_adapter'] = (work / 'p6-mailbox-adapter.json').is_file()
    data['p6_legacy_completion_adapter'] = (work / 'p6-legacy-completion-adapter.json').is_file()
    data['p6_hardware_adapter'] = (work / 'p6-hardware-adapter.json').is_file()
    artifacts = ['objects/Makefile', 'objects/config.h', 'objects/config.log',
                 'source/riscv-isa-sim/smart/sm_system.cfg', 'p6-adapter.json',
                 'source/riscv-isa-sim/spike_main/spike.cc',
                 'source/riscv-isa-sim/spike_main/spike_shared_memory.h']
    if data['p6_dispatch_v2_adapter']:
        dispatch = json.loads((work / 'p6-dispatch-adapter.json').read_text())
        artifacts.append('p6-dispatch-adapter.json')
        artifacts.extend('source/riscv-isa-sim/' + p for p in dispatch['installed_sha256'])
    if data['p6_pcie_proxy_adapter']:
        proxy = json.loads((work / 'p6-pcie-adapter.json').read_text())
        artifacts.extend(['p6-pcie-adapter.json', 'p6-pcie-spike-baseline.cc'])
        artifacts.extend('source/riscv-isa-sim/' + p for p in proxy['installed_sha256'])
    if data['p6_mailbox_adapter']:
        mailbox = json.loads((work / 'p6-mailbox-adapter.json').read_text())
        artifacts.extend(['p6-mailbox-adapter.json', 'p6-mailbox-mmu-baseline.cc'])
        artifacts.extend('source/riscv-isa-sim/' + p for p in mailbox['installed_sha256'])
    if data['p6_legacy_completion_adapter']:
        legacy = json.loads((work / 'p6-legacy-completion-adapter.json').read_text())
        artifacts.extend(['p6-legacy-completion-adapter.json', 'p6-legacy-completion-mmu-baseline.cc',
                          'p6-legacy-completion-processor-baseline.cc'])
        artifacts.extend('source/riscv-isa-sim/' + p for p in legacy['installed_sha256'])
    if returncode == 0:
        if data['p6_hardware_adapter']:
            hardware = json.loads((work / 'p6-hardware-adapter.json').read_text())
            artifacts.append('p6-hardware-adapter.json')
            artifacts.extend('source/riscv-isa-sim/' + p for p in hardware['installed_sha256'])
            artifacts.extend('p6-hardware-baseline-' + p.replace('/', '_')
                             for p in hardware['baseline_sha256'])
        artifacts.append('objects/spike')
        artifacts.extend(str(p.relative_to(work)) for p in (work / 'objects').glob('*.so')
                         if p.is_file())
        help_run = subprocess.run([str(spike), '--help'], stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT, text=True, timeout=30)
        (work / 'help.txt').write_text(help_run.stdout)
        data['published_native_entry_present'] = '--pcie-socket' in help_run.stdout
        data['dependencies'] = subprocess.check_output(['ldd', str(spike)], text=True)
        data['build_notes'] = subprocess.check_output(['readelf', '-n', str(spike)], text=True)
    text = (source / 'spike_main/spike.cc').read_text()
    data['legacy_ddr_fd_hooks_present'] = all(x in text for x in ('p1-ddr0-fd', 'p1-ddr1-fd'))
    data['files'] = {p: digest(work / p) for p in artifacts if (work / p).is_file()}
    (work / 'build-result.json').write_text(json.dumps(data, indent=2) + '\n')


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--simulator', type=Path, required=True)
    ap.add_argument('--revision', default=SIMULATOR_REVISION,
                    help='Simulator commit/ref to archive (default: pinned P6 baseline); ignores worktree edits')
    ap.add_argument('--work', type=Path, required=True, help='New isolated build directory')
    ap.add_argument('--jobs', type=int, default=4)
    ap.add_argument('--configure-arg', action='append', default=[])
    ap.add_argument('--snapshot-only', action='store_true')
    ap.add_argument('--p6-shared-ddr', action='store_true',
                    help='Apply opt-in shared DDR adapter to this snapshot')
    ap.add_argument('--p6-dispatch-v2', action='store_true',
                    help='Also install the opt-in 48-slot dispatcher (requires shared DDR)')
    ap.add_argument('--p6-pcie-proxy', action='store_true',
                    help='Also install the opt-in PCIe proxy (requires dispatcher v2)')
    ap.add_argument('--p6-mailbox', action='store_true',
                    help='Install per-die mailbox routing for dispatcher v2')
    ap.add_argument('--p6-legacy-completion', action='store_true',
                    help='Install old BIN completion and local DDR1 IRQ vectors (requires mailbox)')
    ap.add_argument('--p6-hardware', action='store_true',
                    help='Install hardware ATU/HDMA and cross-card mailbox transport')
    args = ap.parse_args()
    src, work = args.simulator.resolve(), args.work.resolve()
    if args.jobs < 1:
        ap.error('--jobs must be positive')
    if args.p6_dispatch_v2 and not args.p6_shared_ddr:
        ap.error('--p6-dispatch-v2 requires --p6-shared-ddr')
    if args.p6_pcie_proxy and not args.p6_dispatch_v2:
        ap.error('--p6-pcie-proxy requires --p6-dispatch-v2')
    if args.p6_mailbox and not args.p6_dispatch_v2:
        ap.error('--p6-mailbox requires --p6-dispatch-v2')
    if args.p6_legacy_completion and not args.p6_mailbox:
        ap.error('--p6-legacy-completion requires --p6-mailbox')
    if args.p6_hardware and not (args.p6_legacy_completion and args.p6_pcie_proxy):
        ap.error('--p6-hardware requires --p6-legacy-completion and --p6-pcie-proxy')
    protected = [src, REPO / 'build', REPO / 'zc_simulator/simu',
                 REPO / 'zc_simulator/desktop'] + [REPO / f'zc_simulator/p{i}' for i in range(6)]
    if any(work == p or p in work.parents or work in p.parents for p in protected):
        ap.error('build directory overlaps simulator sources or legacy artifacts')
    # Resolve the requested revision and its gitlink before creating anything.
    # A checked-out branch/submodule or untracked test must not select our baseline.
    commit = git(src, 'rev-parse', '--verify', args.revision + '^{commit}')
    submodule = Path('riscv-isa-sim/smart_model')
    tree_entry = git(src, 'ls-tree', commit, str(submodule)).split()
    if len(tree_entry) != 4 or tree_entry[:2] != ['160000', 'commit']:
        ap.error('requested simulator revision has no smart_model gitlink')
    model_repo = src / submodule
    model_commit = git(model_repo, 'rev-parse', '--verify', tree_entry[2] + '^{commit}')
    repos = [('simulator', src, Path('.'), commit),
             ('smart_model', model_repo, submodule, model_commit)]
    work.mkdir(parents=True, exist_ok=False)
    snapshot = work / 'source'
    snapshot.mkdir()
    meta = {}
    for name, repo, relative, commit in repos:
        archive = work / f'{name}.tar'
        target = snapshot / relative
        target.mkdir(parents=True, exist_ok=True)
        subprocess.run(['git', '-C', str(repo), 'archive', '--format=tar',
                        '--output=' + str(archive), commit], check=True)
        subprocess.run(['tar', '-xf', str(archive), '-C', str(target)], check=True)
        meta[name] = dict(source=str(repo), commit=commit, archive_sha256=digest(archive))
    objects = work / 'objects'
    objects.mkdir()
    configure = [str(snapshot / 'riscv-isa-sim/configure'),
                 '--prefix=' + str(work / 'install')] + args.configure_arg
    build = ['make', f'-j{args.jobs}', 'spike']
    meta.update(requested_revision=args.revision,
                configure=configure, build=build, snapshot_only=args.snapshot_only,
                compiler=subprocess.check_output(['g++', '--version'], text=True))
    (work / 'source.json').write_text(json.dumps(meta, indent=2) + '\n')
    if args.p6_shared_ddr:
        from apply_spike_adapter import apply
        apply(work)
    if args.p6_dispatch_v2:
        from apply_dispatch_adapter import apply as apply_dispatch
        apply_dispatch(work)
    if args.p6_pcie_proxy:
        from apply_pcie_adapter import apply as apply_pcie
        apply_pcie(work)
    if args.p6_mailbox:
        from apply_mailbox_adapter import apply as apply_mailbox
        apply_mailbox(work)
    if args.p6_legacy_completion:
        from apply_legacy_completion import apply as apply_legacy
        apply_legacy(work)
    if args.p6_hardware:
        from apply_hardware_adapter import apply as apply_hardware
        apply_hardware(work)
    if args.snapshot_only:
        print('Snapshot:', work)
        return
    code = 0
    for name, command in [('configure', configure), ('build', build)]:
        with (work / f'{name}.log').open('w') as log:
            code = subprocess.run(command, cwd=objects, stdout=log,
                                  stderr=subprocess.STDOUT).returncode
        if code:
            break
    record_build(work, code)
    print('Build record:', work / 'build-result.json', flush=True)
    raise SystemExit(code)


if __name__ == '__main__':
    main()
