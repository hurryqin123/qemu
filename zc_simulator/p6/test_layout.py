"""Fixed routing must fit BAR/low39/ATU resources without address aliases."""
from dataclasses import replace
import json
from pathlib import Path
import tempfile
import unittest

from p6_layout import Layout, load_layout, NOC, GLOBAL


class LayoutTest(unittest.TestCase):
    def test_all_routes_preserve_each_byte_and_select_correct_die(self):
        layout = Layout()
        entries = layout.entries()
        self.assertEqual(len(entries['inbound']), 16 * 8)
        self.assertEqual(len(entries['outbound']), 16 * 14)
        for card in range(8):
            for chip in (0, 1):
                for peer in range(8):
                    if card == peer:
                        continue
                    for ep in (0, 1):
                        out = next(e for e in entries['outbound'] if
                                   (e['card'], e['ep'], e['peer'], e['peer_ep']) ==
                                   (card, chip, peer, ep))
                        for die in range(8):
                            inbound = next(e for e in entries['inbound'] if
                                           (e['card'], e['ep'], e['die']) == (peer, ep, die))
                            for delta in (0, 32, layout.window_size - 1):
                                syspa = layout.external(chip, peer, ep, die, delta)
                                self.assertEqual((syspa >> 44, (syspa >> 42) & 3,
                                                  (syspa >> 40) & 3, (syspa >> 39) & 1),
                                                 (1, chip, 0, 1))
                                noc = NOC | (syspa & (GLOBAL - 1))
                                pci = out['target'] + noc - out['base']
                                self.assertTrue(out['base'] <= noc <= out['limit'])
                                self.assertTrue(inbound['base'] <= pci <= inbound['limit'])
                                self.assertEqual(inbound['target'] + pci - inbound['base'],
                                                 layout.target(die, delta))

    def test_invalid_plans_rejected_before_launch(self):
        for field, value in [('cards', 9), ('cards', True), ('dies', 16),
                             ('bar_size', 3 << 30), ('bar_size', 1 << 42),
                             ('bar_base', 0x1000010000), ('bar_base', 1 << 46),
                             ('inbound_offset', 1), ('inbound_offset', 1 << 35),
                             ('ddr_offset', 0xfa0000), ('ddr_offset', 0x1000000),
                             ('ddr_offset', 1 << 38), ('window_size', -32),
                             ('low_stride', 32), ('low_base', 1 << 39),
                             ('chip0_ep', 2)]:
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                replace(Layout(), **{field: value})
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'layout.json'
            for text in ('{"cards":8,"cards":8}', '{"typo":1}', '[]'):
                path.write_text(text)
                with self.assertRaises(ValueError):
                    load_layout(path)
        self.assertEqual(load_layout(Path(__file__).parent / 'profiles/8cards-fixed.json'), Layout())

    def test_independent_card_ep_windows_and_entry_budget(self):
        layout = Layout()
        addresses = {layout.external(0, card, ep, die)
                     for card in range(8) for ep in (0, 1) for die in range(8)}
        self.assertEqual(len(addresses), 128)
        entries = layout.entries()
        for direction, items in entries.items():
            for card in range(8):
                for ep in (0, 1):
                    windows = sorted((e['base'], e['limit']) for e in items
                                     if e['card'] == card and e['ep'] == ep)
                    self.assertLessEqual(len(windows), 32)
                    self.assertTrue(all(a[1] < b[0] for a, b in zip(windows, windows[1:])))


if __name__ == '__main__':
    unittest.main()
