"""Strict P6 topology contract, independent of legacy launch defaults.

Internal local experiment. Model options describe the target topology; they
are not a claim that the P6 model session is implemented.
"""
from dataclasses import asdict, dataclass
import json
from pathlib import Path

DDR0_BASE, DDR0_SIZE = 0x20000000, 1 << 30
DDR1_BASE, DDR1_SIZE = 0x4000000000, 1 << 38
GLOBAL = 1 << 39
PROFILES = {'p6-4die-dual-ep': 1, 'p6-8die-dual-ep': 2}


def _unique(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError(f'duplicate P6 property: {name}')
        result[name] = value
    return result


@dataclass(frozen=True)
class CardConfig:
    schema: int
    profile: str
    card_id: int
    chip_num: int
    die_num: int
    ep_count: int
    ep_width: int
    pcie_gen: int
    chipid_bw: int
    dieid_bw: int
    hartid_bw: int
    global_enabled: bool

    def __post_init__(self):
        for key, value in asdict(self).items():
            if key not in ('profile', 'global_enabled') and type(value) is not int:
                raise ValueError(f'{key} must be an integer')
        if type(self.profile) is not str or self.profile not in PROFILES:
            raise ValueError('an explicit P6 four/eight-die profile is required')
        if (self.schema != 1 or not 0 <= self.card_id < 1 << 32 or
                self.chip_num != PROFILES[self.profile] or self.die_num != 4 or
                self.ep_count != 2 or self.ep_width != 8 or
                self.pcie_gen not in (4, 5) or self.chipid_bw != 2 or
                self.dieid_bw != 2 or self.hartid_bw != 5 or
                self.global_enabled is not True):
            raise ValueError('inconsistent P6 topology/address/link configuration')

    @property
    def die_count(self):
        return self.chip_num * self.die_num

    def global_address(self, chip, die, local, length=1):
        if any(type(v) is not int for v in (chip, die, local, length)):
            raise ValueError('address fields must be integers')
        if not (0 <= chip < self.chip_num and 0 <= die < self.die_num and
                0 <= local < GLOBAL and 0 < length <= GLOBAL - local):
            raise ValueError('global address exceeds topology or local field')
        return (chip << 42) | (die << 40) | GLOBAL | local

    def regions(self):
        result = [dict(kind='ddr0', chip=None, die=None,
                       base=DDR0_BASE, size=DDR0_SIZE)]
        for chip in range(self.chip_num):
            for die in range(self.die_num):
                result.append(dict(kind='ddr1', chip=chip, die=die,
                                   base=self.global_address(chip, die, DDR1_BASE),
                                   size=DDR1_SIZE))
        return result

    def spike_topology_args(self):
        return [f'--chip-num={self.chip_num}', f'--die-num={self.die_num}',
                '--chipid-bw=2', '--dieid-bw=2', '--hartid-bw=5', '--glb-en']

    def qemu_devices(self, *, test_memory_only=False):
        if not test_memory_only:
            raise ValueError('P6 model session is not implemented; '
                             'explicit test-memory-only is required')
        card = f'p6card{self.card_id}'
        args = ['-device',
                f'zc-sim-card,id={card},card-id={self.card_id},'
                f'chip-num={self.chip_num},die-num=4,pcie-gen={self.pcie_gen},'
                'test-memory-only=on']
        for ep in range(2):
            args += ['-device', f'zc-pcie-p6,id={card}ep{ep},card={card},ep-id={ep}']
        return args

    def describe(self):
        return dict(config=asdict(self), regions=self.regions(),
                    target_spike_topology_args=self.spike_topology_args(),
                    model_session_implemented=False,
                    dispatch_slots=6 * self.die_count,
                    processor_capacity=7 * self.die_count)


def load(path):
    data = json.loads(Path(path).read_text(), object_pairs_hook=_unique)
    if not isinstance(data, dict):
        raise ValueError('P6 profile must be a JSON object')
    try:
        return CardConfig(**data)
    except TypeError as exc:
        raise ValueError(f'unknown or missing P6 property: {exc}') from exc
