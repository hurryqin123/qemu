"""Check FD ownership and rejection at the actual Unix memory export boundary."""
import array
import fcntl
import os
from pathlib import Path
import socket
import struct
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / 'tools/p6'))
from config import load
from memory_export import MemoryExport


class ExportTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='p6-export-test-')
        self.addCleanup(self.tmp.cleanup)
        self.cfg = load(HERE / 'profiles/4die-dual-ep.json')
        self.fds = []
        self.addCleanup(self.close_fds)
        for region in self.cfg.regions():
            fd = os.memfd_create('p6-test', os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
            self.fds.append(fd)
            os.ftruncate(fd, region['size'])
            fcntl.fcntl(fd, fcntl.F_ADD_SEALS,
                        fcntl.F_SEAL_GROW | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_SEAL)
        self.packet = struct.pack('<8s6I', b'ZCP6MEM1', 1, 0, 1, 1, 4, 5)
        self.packet += b''.join(struct.pack('<QQ', r['base'], r['size'])
                                for r in self.cfg.regions())

    def close_fds(self):
        for fd in self.fds:
            os.close(fd)

    def send(self, packet, fds, receiver):
        with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as peer:
            peer.connect(str(receiver.path))
            peer.sendmsg([packet], [(socket.SOL_SOCKET, socket.SCM_RIGHTS,
                                     array.array('i', fds))])
        receiver.receive(self.cfg)

    def test_transfers_live_shared_backing_and_closes_copies(self):
        path = Path(self.tmp.name) / 'export'
        with MemoryExport(path) as receiver:
            self.send(self.packet, self.fds, receiver)
            copies = receiver.fds[:]
            os.pwrite(copies[1], b'global', 123)
            self.assertEqual(os.pread(self.fds[1], 6, 123), b'global')
            self.assertEqual(len(receiver.spike_args()), 5)
            self.assertTrue(all(not os.get_inheritable(fd) for fd in copies))
        self.assertFalse(path.exists())
        for fd in copies:
            with self.assertRaises(OSError):
                os.fstat(fd)

    def test_rejects_bad_packet_count_alias_size_and_truncation_without_leaks(self):
        invalid = [(self.packet.replace(b'ZCP6MEM1', b'ZCP6MEM2'), self.fds),
                   (self.packet, self.fds[:-1]),
                   (self.packet, [self.fds[0]] * 5),
                   (self.packet, list(reversed(self.fds))),
                   (self.packet, self.fds * 4),
                   (self.packet + b'x' * 1000, self.fds)]
        for index, (packet, fds) in enumerate(invalid):
            with self.subTest(index=index), MemoryExport(
                    Path(self.tmp.name) / f'bad-{index}') as receiver:
                before = len(os.listdir('/proc/self/fd'))
                with self.assertRaises(ValueError):
                    self.send(packet, fds, receiver)
                self.assertEqual(receiver.fds, [])
                self.assertEqual(len(os.listdir('/proc/self/fd')), before)

    def test_rejects_unsealed_and_readonly_fds(self):
        unsealed = os.memfd_create('p6-unsealed', os.MFD_ALLOW_SEALING)
        os.ftruncate(unsealed, self.cfg.regions()[0]['size'])
        readonly = os.open(f'/proc/self/fd/{self.fds[0]}', os.O_RDONLY | os.O_CLOEXEC)
        try:
            for index, fd in enumerate((unsealed, readonly)):
                with self.subTest(index=index), MemoryExport(
                        Path(self.tmp.name) / f'access-{index}') as receiver:
                    with self.assertRaises(ValueError):
                        self.send(self.packet, [fd] + self.fds[1:], receiver)
        finally:
            os.close(unsealed)
            os.close(readonly)


if __name__ == '__main__':
    unittest.main()
