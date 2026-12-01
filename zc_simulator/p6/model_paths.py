"""Default P6 model built from a pinned liard_qemu_pcie revision."""
from pathlib import Path

HERE = Path(__file__).resolve().parent
SIMULATOR_REVISION = 'fa4b36d1235b589d01e2cc08c090bb09c0b88a9c'
BUILD = HERE / 'build/liard-fa4b36d1'
