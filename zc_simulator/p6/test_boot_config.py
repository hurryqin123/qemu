"""Boot config rejection must precede image writes; pins survive model resets."""
import os
from pathlib import Path
import struct
import sys
import tempfile
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools/p6'))
from boot_config import BootConfig


class BootTest(unittest.TestCase):
    def test_load_and_export_with_original_output_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self.config(root)
            boot = BootConfig(cfg, 4)
            fds = [os.memfd_create('boot-ddr0'), os.memfd_create('boot-ddr1')]
            try:
                sizes = [1 << 30, 1 << 38]
                for fd, size in zip(fds, sizes):
                    os.ftruncate(fd, size)
                memory = SimpleNamespace(fds=fds, regions=[
                    dict(base=0x20000000, size=sizes[0]),
                    dict(base=0xc000000000, size=sizes[1])])
                boot.load(memory)
                self.assertEqual(os.pread(fds[0], 4, 0x20000000), b'code')
                self.assertEqual(os.pread(fds[1], 4, 0x800000), b'code')
                self.assertEqual(os.pread(fds[1], 4, 0x700000), b'seed')
                self.assertEqual(os.pread(fds[0], 4, 0x20200), struct.pack('<I', 2))
                self.assertEqual(struct.unpack('<8Q', os.pread(fds[0], 64, 0x20400))[1:3],
                                 (0, 0x40000000))
                boot.export(memory)
                self.assertEqual((root / 'out.bin').read_bytes(), b'seed')
                (root / 'code.bin').write_bytes(b'changed')
                os.pwrite(fds[1], b'keep', 0x700000)
                with self.assertRaisesRegex(ValueError, 'changed'):
                    boot.load(memory)
                self.assertEqual(os.pread(fds[1], 4, 0x700000), b'keep')
            finally:
                for fd in fds:
                    os.close(fd)

    @staticmethod
    def config(root):
        (root / 'code.bin').write_bytes(b'code')
        (root / 'seed.bin').write_bytes(b'seed')
        cfg = root / 'firmware.cfg'
        cfg.write_text('''runtime_func:1
pc_num:2
// Same three-field syntax as the P5 BIN configuration.
[1,0x40000000,./code.bin]
[16,0x4000800000,./code.bin]
ddr_input_num:1
[0x4000700000,./seed.bin]
ddr_output_num:1
[0x4000700000,./out.bin,4]
l1buf_input_num:0
l1buf_output_num:0
''')
        return cfg

    def test_bad_configs_and_reserved_or_missing_memory(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self.config(root)
            baseline = cfg.read_text()
            for before, after in [('pc_num:2', 'pc_num:3'),
                                  ('[16,', '[1,'), ('[16,', '[128,'),
                                  ('[16,', '[0,'),
                                  ('./code.bin]', './missing.bin]'),
                                  ('l1buf_input_num:0', 'l1buf_input_num:1\n[0x10000000,./seed.bin]'),
                                  ('./out.bin,4', './code.bin,4'),
                                  ('runtime_func:1', 'runtime_func:0'),
                                  ('runtime_func:1', 'runtime_func:1\nruntime_func:1')]:
                cfg.write_text(baseline.replace(before, after))
                with self.subTest(after=after), self.assertRaises(ValueError):
                    BootConfig(cfg, 4)
            cfg.write_text(baseline)
            memory = SimpleNamespace(fds=[-1], regions=[dict(base=0x20000000, size=1 << 30)])
            for address, size in [(0x20020000, 8), (0x20300000, 4), (0x20000000, 0),
                                  (0x4000000000, 4), (0xc000000000, 4)]:
                with self.subTest(address=address), self.assertRaises(ValueError):
                    BootConfig.region(memory, address, size)
            self.assertEqual(BootConfig.region(memory, 0x40000000, 4), (-1, 0x20000000))

    def test_overlapping_images_rejected_before_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self.config(root)
            cfg.write_text(cfg.read_text().replace('0x4000700000,./seed.bin',
                                                   '0x4000800000,./seed.bin'))
            boot = BootConfig(cfg, 4)
            fds = [os.memfd_create('overlap-ddr0'), os.memfd_create('overlap-ddr1')]
            try:
                memory = SimpleNamespace(fds=fds, regions=[dict(base=0x20000000, size=1 << 30),
                    dict(base=0xc000000000, size=1 << 38)])
                with self.assertRaisesRegex(ValueError, 'overlapping distinct'):
                    boot.load(memory)
                self.assertTrue(all(os.fstat(fd).st_size == 0 for fd in fds))
            finally:
                for fd in fds:
                    os.close(fd)


if __name__ == '__main__':
    unittest.main()
