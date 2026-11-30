"""Validate P6 backing transfer, optionally retaining its supervisor socket."""
import array
import fcntl
import os
from pathlib import Path
import socket
import stat
import struct

MAGIC = b'ZCP6MEM1'
MAX_REGIONS = 9


class MemoryExport:
    def __init__(self, path):
        self.path = Path(path)
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        self.fds = []
        self.peer = None
        self.listener.bind(str(self.path))
        self.listener.listen(1)
        self.listener.settimeout(10)

    def receive(self, config, *, session=False):
        if self.fds:
            raise ValueError('memory export already received')
        peer = self.listener.accept()[0]
        try:
            peer.settimeout(10)
            packet, ancillary, flags, _ = peer.recvmsg(
                32 + 16 * MAX_REGIONS, socket.CMSG_SPACE(MAX_REGIONS * 4),
                socket.MSG_CMSG_CLOEXEC)
        except BaseException:
            peer.close()
            raise
        if session:
            self.peer = peer
        else:
            peer.close()
        received = []
        try:
            valid_ancillary = True
            for level, kind, data in ancillary:
                if level != socket.SOL_SOCKET or kind != socket.SCM_RIGHTS:
                    valid_ancillary = False
                    continue
                chunk = array.array('i')
                chunk.frombytes(data[:len(data) - len(data) % chunk.itemsize])
                received.extend(chunk)
                valid_ancillary &= len(data) % chunk.itemsize == 0
            regions = config.regions()
            epoch = struct.unpack_from('<I', packet, 16)[0] if len(packet) >= 20 else 0
            expected = struct.pack('<8s6I', b'ZCP6SES1' if session else MAGIC,
                                   1, config.card_id, epoch if session else 1,
                                   config.chip_num, config.die_num, len(regions))
            expected += b''.join(struct.pack('<QQ', r['base'], r['size']) for r in regions)
            if (not valid_ancillary or flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC) or
                    packet != expected or not epoch or len(received) != len(regions)):
                raise ValueError('invalid P6 backing packet/topology/FD count')
            identities = set()
            required = fcntl.F_SEAL_GROW | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_SEAL
            for fd, region in zip(received, regions):
                st = os.fstat(fd)
                seals = fcntl.fcntl(fd, fcntl.F_GET_SEALS)
                identity = (st.st_dev, st.st_ino)
                if (not stat.S_ISREG(st.st_mode) or st.st_size != region['size'] or
                        seals & required != required or seals & fcntl.F_SEAL_WRITE or
                        fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE != os.O_RDWR or
                        identity in identities):
                    raise ValueError('invalid P6 backing size/seals/access/identity')
                identities.add(identity)
            self.fds = received
            received = []
            self.regions = regions
            self.epoch = epoch
        finally:
            for fd in received:
                os.close(fd)

    def spike_args(self):
        if not self.fds:
            raise ValueError('memory export has not been received')
        return [f'--p6-shared-ddr={r["base"]:x}:{r["size"]:x}:{fd}'
                for r, fd in zip(self.regions, self.fds)]

    def release(self):
        for fd in self.fds:
            os.close(fd)
        self.fds = []
        if self.peer:
            self.peer.close()
            self.peer = None

    def close(self):
        self.release()
        self.listener.close()
        self.path.unlink(missing_ok=True)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
