"""P5-style BIN/entry config for the internal P6 software loader.

This bridges file loading and core startup only. It does not emulate P5 MMIO.
"""
import hashlib
import os
from pathlib import Path
import re
import struct


class BootConfig:
    def __init__(self, path, dies):
        self.path = path.resolve()
        sections = {}
        current = None
        for raw in self.path.read_text().splitlines():
            line = raw.split('#', 1)[0].split('//', 1)[0].strip()
            if not line:
                continue
            item = re.fullmatch(r'(runtime_func|pc_num|ddr_input_num|ddr_output_num|'
                                r'l1buf_input_num|l1buf_output_num)\s*:\s*(\d+)', line)
            if item:
                key, number = item.groups()
                if key in sections:
                    raise ValueError('duplicate boot config section: ' + key)
                sections[key] = (int(number), [])
                current = key
                continue
            if not (line.startswith('[') and line.endswith(']') and current):
                raise ValueError('invalid boot config line: ' + line)
            fields = [v.strip() for v in line[1:-1].split(',')]
            sections[current][1].append(fields)
        required = {'runtime_func', 'pc_num', 'ddr_input_num', 'ddr_output_num',
                    'l1buf_input_num', 'l1buf_output_num'}
        if set(sections) != required or sections['runtime_func'] != (1, []):
            raise ValueError('P6 boot config requires runtime_func:1 and all section counts')
        for key, (count, entries) in sections.items():
            if key != 'runtime_func' and len(entries) != count:
                raise ValueError('boot config count mismatch: ' + key)
        if sections['l1buf_input_num'][0] or sections['l1buf_output_num'][0]:
            raise ValueError('P6 BIN loader currently supports DDR files; L1 files need model access')
        if not 1 <= sections['pc_num'][0] <= dies * 6:
            raise ValueError('P6 BIN loader requires 1..48 selected worker harts')
        self.programs, self.inputs, self.outputs = [], [], []
        for fields in sections['pc_num'][1]:
            if len(fields) not in (3, 4):
                raise ValueError('PC entry is [hart, load/entry, BIN, optional SP]')
            hart, pc = int(fields[0], 0), int(fields[1], 0)
            die, core = hart >> 5, hart & 31
            cores = (1, 2, 16, 17, 18, 19)
            if die >= dies or core not in cores or hart < 0:
                raise ValueError('invalid P6 worker hart: ' + fields[0])
            slot = die * 6 + cores.index(core)
            if any(p['slot'] == slot for p in self.programs):
                raise ValueError('duplicate P6 worker hart')
            sp = int(fields[3], 0) if len(fields) == 4 else 0x4002000000 - cores.index(core) * 0x10000
            if pc & 1 or sp & 15 or not 0x4000000000 < sp < 0x8000000000:
                raise ValueError('invalid PC/SP alignment or stack DDR range')
            target = self.physical(die, pc)
            source = (self.path.parent / fields[2]).resolve()
            if not source.is_file() or not source.stat().st_size:
                raise ValueError('empty/missing BIN: ' + str(source))
            self.programs.append(dict(slot=slot, pc=pc, sp=sp, target=target, source=source))
        for key, output in (('ddr_input_num', False), ('ddr_output_num', True)):
            for fields in sections[key][1]:
                if len(fields) != (3 if output else 2):
                    raise ValueError('DDR input=[SYS_PA,file], output=[SYS_PA,file,size]')
                address = int(fields[0], 0)
                if address < 1 << 39:
                    address = self.physical(0, address)
                source = (self.path.parent / fields[1]).resolve()
                if output:
                    self.outputs.append((address, int(fields[2], 0), source))
                else:
                    if not source.is_file() or not source.stat().st_size:
                        raise ValueError('empty/missing DDR input')
                    self.inputs.append((address, source))
        paths = [self.path, *(p['source'] for p in self.programs),
                 *(p for _, p in self.inputs)]
        self.hashes = {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}
        if any(str(p) in self.hashes for _, _, p in self.outputs):
            raise ValueError('boot output must not overwrite a pinned input/config')

    @staticmethod
    def physical(die, local):
        if 0x20000000 <= local < 0x60000000:
            return local
        if 0x4000000000 <= local < 0x8000000000:
            return (1 << 39) | die << 40 | local
        raise ValueError('BIN load/entry must use local DDR0 or DDR1')

    @staticmethod
    def region(memory, address, size):
        if size <= 0:
            raise ValueError('empty boot transfer')
        for region, fd in zip(memory.regions, memory.fds):
            offset = address - region['base']
            if 0 <= offset <= region['size'] and size <= region['size'] - offset:
                # Reserve software monitor metadata/code/stack and PCIe proxy.
                if region['base'] == 0x20000000 and (
                    address < 0x20060000 and address + size > 0x20020000 or
                    address < 0x20302000 and address + size > 0x20300000):
                    raise ValueError('image overlaps P6 loader/proxy reserved DDR0')
                return fd, offset
        raise ValueError('boot transfer outside P6 DDR: ' + hex(address))

    def validate(self, memory):
        for name, expected in self.hashes.items():
            if hashlib.sha256(Path(name).read_bytes()).hexdigest() != expected:
                raise ValueError('boot input changed; restart with new config: ' + name)
        writes = [(p['target'], p['source']) for p in self.programs] + self.inputs
        validated = []
        for address, source in writes:
            fd, offset = self.region(memory, address, source.stat().st_size)
            validated.append((fd, offset, source))
        for address, size, _ in self.outputs:
            self.region(memory, address, size)
        # Reject ambiguous program/data overlap, allowing identical shared code.
        for i, (fd, offset, source) in enumerate(validated):
            for other_fd, other_off, other_source in validated[:i]:
                if fd == other_fd and offset < other_off + other_source.stat().st_size and \
                        other_off < offset + source.stat().st_size and \
                        (offset != other_off or source.read_bytes() != other_source.read_bytes()):
                    raise ValueError('overlapping distinct P6 boot images/data')
        return validated

    def load(self, memory):
        validated = self.validate(memory)
        for fd, offset, source in validated:
            with source.open('rb') as f:
                while data := f.read(1024 * 1024):
                    if os.pwrite(fd, data, offset) != len(data):
                        raise OSError('short boot image write')
                    offset += len(data)
        fd = memory.fds[0]
        table = b''.join(struct.pack('<8Q', 0, p['slot'], p['pc'], p['sp'], 0, 0, 0, 0)
                         for p in self.programs)
        os.pwrite(fd, table, 0x20400)
        os.pwrite(fd, struct.pack('<I', len(self.programs)), 0x20200)

    def export(self, memory):
        for address, size, target in self.outputs:
            fd, offset = self.region(memory, address, size)
            with target.open('wb') as f:
                while size:
                    data = os.pread(fd, min(size, 1024 * 1024), offset)
                    if not data:
                        raise OSError('short boot result read')
                    f.write(data)
                    size -= len(data)
                    offset += len(data)
