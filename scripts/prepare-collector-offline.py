#!/usr/bin/env python3
"""Prepare the locked Windows wheelhouse on a connected build machine, never in a download request.

Usage: uv tool run --from pip python scripts/prepare-collector-offline.py
Run this before building the platform image or refreshing a source checkout.
"""
import argparse
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'shared'))
from collector_offline import TARGET, verify_offline_assets  # noqa: E402


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true', help='offline verification only')
    args = parser.parse_args()
    target = ROOT / 'collector' / 'offline' / TARGET
    if args.check:
        manifest, _ = verify_offline_assets(ROOT)
        print(f'Windows x64 / CPython 3.12: {len(manifest["wheels"])} locked wheels verified')
        return
    with tempfile.TemporaryDirectory(prefix='aiops-offline-prepare-') as temporary:
        staging = Path(temporary)
        copied = staging / 'collector' / 'offline' / TARGET
        copied.mkdir(parents=True)
        for filename in ('manifest.json', 'requirements.lock'):
            shutil.copy2(target / filename, copied / filename)
        # -I and an explicit index avoid accidental user installation settings; this is the only online step.
        subprocess.run([sys.executable, '-I', '-m', 'pip', '--disable-pip-version-check', 'download',
                        '--index-url', 'https://pypi.org/simple', '--platform', 'win_amd64',
                        '--python-version', '312', '--implementation', 'cp', '--abi', 'cp312',
                        '--only-binary=:all:', '--no-deps', '--require-hashes',
                        '--dest', str(copied / 'wheels'), '-r', str(copied / 'requirements.lock')], check=True)
        manifest, wheels = verify_offline_assets(staging)
        # Avoid partial replacement while a platform request is packaging an older generation.
        final = target / 'wheels'
        if final.exists():
            existing = {p.name for p in final.iterdir()}
            if existing != {p.name for p in wheels}:
                raise RuntimeError('Existing wheelhouse differs; prepare in a fresh checkout before deployment')
            verify_offline_assets(ROOT)
        else:
            shutil.copytree(copied / 'wheels', final)
        print(f'Prepared {len(manifest["wheels"])} Windows wheels; Windows machine acceptance still required.')


if __name__ == '__main__':
    main()
