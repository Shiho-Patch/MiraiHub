"""Package an already built UI: npm run build, then python scripts/build_ui_update.py."""
from __future__ import annotations

import argparse
import hashlib
import json
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def build(source: Path, target: Path, version: str) -> Path:
    files = {path.relative_to(source).as_posix(): path.read_bytes()
             for path in sorted(source.rglob('*')) if path.is_file()}
    if not {'index.html', 'login.html', 'join.html'} <= set(files):
        raise ValueError('Build the UI first: cd admin/ui && npm run build')
    manifest = {'backend_version': version,
                'files': {name: hashlib.sha256(content).hexdigest() for name, content in files.items()}}
    target.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(target, 'w', compression=zipfile.ZIP_DEFLATED) as bundle:
        for name, content in files.items():
            bundle.writestr(name, content)
        bundle.writestr('ui-update.json', json.dumps(manifest, sort_keys=True))
    return target


if __name__ == '__main__':
    version = json.loads((ROOT / 'desktop/version.json').read_text(encoding='utf-8-sig'))['version']
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=ROOT / 'dist' / f'miraihub-{version}-ui.zip')
    args = parser.parse_args()
    print(build(ROOT / 'admin/ui/dist', args.output, version))
