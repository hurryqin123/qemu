"""Format final Spike adapter outputs with the archived simulator policy."""
from pathlib import Path
import subprocess
import tempfile


def format_files(files, config):
    # Pin the major version so a checkout produces reproducible adapter hashes.
    command = 'clang-format-14'
    version = subprocess.check_output([command, '--version'], text=True).strip()
    with tempfile.TemporaryDirectory(prefix='p6-clang-format-') as tmp:
        root = Path(tmp)
        (root / '.clang-format').write_bytes(config)
        paths = []
        for name, value in files.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(value)
            paths.append(str(path))
        subprocess.run([command, '--style=file', '-i', *paths], check=True)
        subprocess.run([command, '--style=file', '--dry-run', '--Werror', *paths],
                       check=True)
        return {name: (root / name).read_text() for name in files}, version
