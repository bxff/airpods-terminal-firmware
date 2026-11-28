"""Collect the verbatim license and notice texts alongside a firmware download."""
import argparse
import json
from pathlib import Path
import subprocess


REPO = Path(__file__).resolve().parents[1]
PROJECT_FILES = (
    'THIRD-PARTY-NOTICES.md', 'LICENSE.txt', 'LICENSE-EXCEPTIONS.md',
    '3rd-party/fdk-aac/README.USBPods.md', '3rd-party/fdk-aac/NOTICE',
    '3rd-party/ldacBT/libldac/NOTICE', '3rd-party/lhdcv5/NOTICE',
    'src/btstack/LICENSE.txt',
)
SDK_FILES = (
    'LICENSE.TXT', 'lib/tinyusb/LICENSE', 'lib/btstack/LICENSE',
    'src/rp2_common/pico_btstack/LICENSE.RP', 'lib/cyw43-driver/LICENSE',
    'lib/cyw43-driver/LICENSE.RP',
)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--sdk', required=True, type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    files = [(name, REPO / name) for name in PROJECT_FILES]
    files.append(('Apache License 2.0 (ldacBT, libldac, and LHDC V5)',
                  REPO / '3rd-party/ldacBT/LICENSE'))
    files.extend(('pico-sdk/' + name, args.sdk / name) for name in SDK_FILES)
    metadata = subprocess.check_output([
        'cargo', 'metadata', '--offline', '--locked', '--format-version', '1',
        '--manifest-path', str(REPO / '3rd-party/lhdcv5/Cargo.toml'),
    ])
    for package in sorted(json.loads(metadata)['packages'], key=lambda p: (p['name'], p['version'])):
        if package['source'] is None:
            continue
        folder = Path(package['manifest_path']).parent
        licenses = sorted(p for p in folder.glob('LICENSE*') if p.is_file())
        if not licenses:
            raise RuntimeError(f'Missing license text for {folder.name}')
        files.extend((f"{package['name']} {package['version']}/{p.name}", p) for p in licenses)

    contents = []
    for label, path in files:
        contents.append(f'\n===== {label} =====\n\n'.encode() + path.read_bytes() + b'\n')
    with args.output.open('xb') as output:
        output.writelines(contents)


if __name__ == '__main__':
    main()
