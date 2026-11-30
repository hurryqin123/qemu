"""Address plan for the internal, local P6 persistent CP experiment."""
from dataclasses import asdict, dataclass
import json
from pathlib import Path

NOC = 3 << 39
GLOBAL = 1 << 39
DDR_SIZE = 1 << 38


def global_ddr(die):
    return 0xc000000000 | die << 40


def unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f'duplicate layout property: {key}')
        result[key] = value
    return result


@dataclass(frozen=True)
class Layout:
    schema: int = 1
    cards: int = 8
    dies: int = 8
    pcie_gen: int = 4
    bar_size: int = 1 << 35
    bar_base: int = 1 << 36
    inbound_offset: int = 0x100000
    window_size: int = 1 << 25
    ddr_offset: int = 0x2000000
    low_base: int = 0x10000000
    low_stride: int = 1 << 30
    chip0_ep: int = 0
    chip1_ep: int = 1

    def __post_init__(self):
        if any(type(v) is not int for v in asdict(self).values()):
            raise ValueError('layout fields must be integers')
        if (self.schema != 1 or not 1 <= self.cards <= 8 or
                self.dies not in (4, 8) or self.pcie_gen not in (4, 5) or
                self.chip0_ep not in (0, 1) or self.chip1_ep not in (0, 1)):
            raise ValueError('invalid P6 cards/dies/link/egress configuration')
        if (not 1 << 20 <= self.bar_size <= 1 << 41 or
                self.bar_size & (self.bar_size - 1)):
            raise ValueError('bar_size must be a power of two, 1 MiB..2 TiB')
        if (self.bar_base < 1 << 32 or self.bar_base % self.bar_size or
                self.bar_end > 1 << 46):
            raise ValueError('BAR allocation must be aligned and fit below 2^46')
        if (self.window_size < 64 or self.window_size % 32 or
                self.inbound_offset < 0 or self.inbound_offset % 32 or
                self.inbound_offset + self.dies * self.window_size > self.bar_size):
            raise ValueError('die windows must be aligned and fit in each BAR')
        if (self.ddr_offset < 32 or self.ddr_offset % 32 or
                self.ddr_offset + self.window_size > DDR_SIZE or
                (self.ddr_offset - 32 < 0x1000000 and
                 self.ddr_offset + self.window_size > 0xfa0000)):
            raise ValueError('DDR window is outside DDR1 or overlaps firmware stacks')
        if (self.low_base < 0 or self.low_base % 32 or
                self.low_stride < self.dies * self.window_size or
                self.low_stride % 32 or
                self.low_base + (self.cards * 2 - 1) * self.low_stride +
                self.dies * self.window_size > GLOBAL):
            raise ValueError('external low39 windows overlap or exceed 39 bits')

    @property
    def bar_end(self):
        return self.bar_base + self.cards * 2 * self.bar_size

    def bar(self, card, ep):
        self.endpoint(card, ep)
        return self.bar_base + (card * 2 + ep) * self.bar_size

    def endpoint(self, card, ep):
        if type(card) is not int or type(ep) is not int or not (
                0 <= card < self.cards and ep in (0, 1)):
            raise ValueError('invalid card/EP')

    def die(self, die):
        if type(die) is not int or not 0 <= die < self.dies:
            raise ValueError('invalid die index')

    def external(self, chip, peer, ep, die, offset=0):
        self.endpoint(peer, ep)
        self.die(die)
        if type(chip) is not int or not 0 <= chip < self.dies // 4:
            raise ValueError('invalid issuer chip')
        if type(offset) is not int or not 0 <= offset < self.window_size:
            raise ValueError('offset outside die window')
        low = (self.low_base + (peer * 2 + ep) * self.low_stride +
               die * self.window_size + offset)
        return (1 << 44) | chip << 42 | GLOBAL | low

    def target(self, die, offset=0):
        self.die(die)
        if type(offset) is not int or not 0 <= offset < self.window_size:
            raise ValueError('offset outside die window')
        return global_ddr(die) + self.ddr_offset + offset

    def entries(self):
        inbound, outbound = [], []
        span = self.dies * self.window_size
        for card in range(self.cards):
            for ep in range(2):
                for die in range(self.dies):
                    base = self.bar(card, ep) + self.inbound_offset + die * self.window_size
                    inbound.append(dict(card=card, ep=ep, entry=die, die=die,
                                        base=base, limit=base + self.window_size - 1,
                                        target=self.target(die)))
                for peer in range(self.cards):
                    if peer == card:
                        continue
                    for peer_ep in range(2):
                        entry = peer * 2 + peer_ep
                        base = NOC | (self.low_base + entry * self.low_stride)
                        outbound.append(dict(card=card, ep=ep, entry=entry,
                                             peer=peer, peer_ep=peer_ep, base=base,
                                             limit=base + span - 1,
                                             target=self.bar(peer, peer_ep) + self.inbound_offset))
        return dict(inbound=inbound, outbound=outbound)

    def describe(self):
        entries = {direction: [{k: hex(v) if k in ('base', 'limit', 'target') else v
                                for k, v in entry.items()} for entry in items]
                   for direction, items in self.entries().items()}
        return dict(layout=asdict(self), **entries,
                    sys_pa='[45:44] sysid | [43:42] chip | [41:40] die | [39] GA | [38:0] low',
                    note='Local functional CP experiment; no Linux guest or link timing model')


def load_layout(path):
    data = json.loads(Path(path).read_text(), object_pairs_hook=unique)
    if not isinstance(data, dict):
        raise ValueError('layout must be a JSON object')
    address_fields = {'bar_size', 'bar_base', 'inbound_offset', 'window_size',
                      'ddr_offset', 'low_base', 'low_stride'}
    for key in address_fields & data.keys():
        if isinstance(data[key], str):
            data[key] = int(data[key], 0)
    try:
        return Layout(**data)
    except TypeError as exc:
        raise ValueError(f'unknown layout property: {exc}') from exc
