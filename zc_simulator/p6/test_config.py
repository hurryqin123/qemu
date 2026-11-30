"""P6 opt-in contract: reject inconsistent topology before creating resources."""
from dataclasses import asdict, replace
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
sys.path.insert(0, str(REPO / 'zc_simulator/tools/p6'))
from config import CardConfig, load, DDR1_BASE


class ConfigTest(unittest.TestCase):
    def test_profiles_and_address_encoding(self):
        for dies in (4, 8):
            cfg = load(HERE / f'profiles/{dies}die-dual-ep.json')
            self.assertEqual(cfg.die_count, dies)
            self.assertEqual([r['base'] for r in cfg.regions()[1:]],
                             [0xc000000000 + (i << 40) for i in range(dies)])
            self.assertIn('--dieid-bw=2', cfg.spike_topology_args())
            with self.assertRaises(ValueError):
                cfg.qemu_devices()
            with self.assertRaises(ValueError):
                cfg.global_address(cfg.chip_num, 0, DDR1_BASE)
            with self.assertRaises(ValueError):
                cfg.global_address(0, 0, (1 << 39) - 1, 2)

    def test_reject_contradictory_or_legacy_fields(self):
        cfg = load(HERE / 'profiles/4die-dual-ep.json')
        for key, value in [('schema', 2), ('chip_num', 2), ('die_num', 8),
                           ('ep_count', 1), ('ep_width', 16), ('dieid_bw', 3),
                           ('chipid_bw', 3), ('hartid_bw', 4), ('pcie_gen', 3),
                           ('global_enabled', False), ('global_enabled', 1),
                           ('card_id', -1), ('chip_num', True),
                           ('profile', 'legacy')]:
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                replace(cfg, **{key: value})
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'profile.json'
            for data in [dict(asdict(cfg), p3=True), {'profile': cfg.profile}]:
                path.write_text(json.dumps(data))
                with self.assertRaises(ValueError):
                    load(path)
            path.write_text('{"schema":1,"schema":1}')
            with self.assertRaisesRegex(ValueError, 'duplicate'):
                load(path)

    def test_qemu_rejects_invalid_configuration(self):
        base = [str(REPO / 'build/qemu-system-x86_64'), '-L', str(REPO / 'pc-bios'),
                '-machine', 'q35', '-accel', 'qtest', '-display', 'none', '-nodefaults']
        card = 'zc-sim-card,id=card,test-memory-only=on'
        cases = [(['-device', 'zc-sim-card,id=card'], 'test-memory-only'),
                 (['-device', card + ',chip-num=3'], 'chip-num'),
                 (['-device', card + ',die-num=8'], 'die-num'),
                 (['-device', card + ',pcie-gen=3'], 'pcie-gen'),
                 (['-device', card + ',memory-export-socket='], 'empty or too long'),
                 (['-device', card + ',memory-export-socket=' + 'x' * 120],
                  'empty or too long'),
                 (['-device', card + ',memory-export-socket=/no-such-p6/socket'],
                  'export connect'),
                 (['-device', card + ',session-socket='], 'empty or too long'),
                 (['-device', card + ',session-timeout-ms=99'], '100..60000'),
                 (['-device', card + ',session-timeout-ms=60001'], '100..60000'),
                 (['-device', card + ',session-socket=/tmp/a,memory-export-socket=/tmp/b'],
                  'mutually exclusive'),
                 (['-device', card + ',task-queue=on'], 'requires session-socket'),
                 (['-device', card + ',firmware-pcie=on'], 'requires pcie-p2p=on'),
                 (['-device', card + ',firmware-pcie=on,task-queue=on,session-socket=/tmp/a'],
                  'task-queue=off'),
                 (['-device', card + ',pcie-p2p=on'], 'requires session'),
                 (['-device', card + ',pcie-p2p=on,firmware-pcie=on'], 'requires session'),
                 (['-device', card + ',pcie-p2p=on,session-socket=/tmp/a'],
                  'task-queue=on or firmware-pcie=on'),
                 (['-device', card + ',task-timeout-ms=99'], '100..300000'),
                 (['-device', card + ',task-max-bytes=16'], 'aligned to 32'),
                 (['-device', card + ',task-max-bytes=17179869184'], '17179869152'),
                 (['-device', card + ',task-max-bytes=65535'], 'aligned to 32'),
                 (['-device', card + ',task-timeout-ms=300001'], '100..300000'),
                 (['-device', 'zc-pcie-p6,ep-id=0'], 'card link'),
                 (['-device', card, '-device', 'zc-pcie-p6,card=card'], 'ep-id'),
                 (['-device', card, '-device', 'zc-pcie-p6,card=card,ep-id=2'], 'ep-id'),
                 (['-device', card, '-device',
                   'zc-pcie-p6,card=card,ep-id=0,peer-bar-size=3G'], 'power of two'),
                 (['-device', card, '-device',
                   'zc-pcie-p6,card=card,ep-id=0,peer-bar-size=512K'], '1 MiB'),
                 (['-device', card, '-device',
                   'zc-pcie-p6,card=card,ep-id=0,peer-bar-size=4T'], '2 TiB'),
                 (['-device', card, '-device',
                   'zc-pcie-p6,card=card,ep-id=0,window-bar-size=3M'], 'power of two'),
                 (['-device', card, '-device', 'zc-pcie-p6,card=card,ep-id=0',
                   '-device', 'zc-pcie-p6,card=card,ep-id=0'], 'unique'),
                 (['-device', card, '-device',
                   'zc-sim-card,id=other,test-memory-only=on'], 'unique'),
                 (['-device', card, '-device',
                   'zc-pcie-p6,card=card,ep-id=0,p3=on'], 'not found')]
        for args, message in cases:
            with self.subTest(args=args):
                p = subprocess.run(base + args, capture_output=True, text=True, timeout=10)
                self.assertNotEqual(p.returncode, 0)
                self.assertIn(message, p.stderr)


if __name__ == '__main__':
    unittest.main()
