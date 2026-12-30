"""Rebuild the bundled wheel offline, or verify the release without writing it."""
import argparse
import hashlib
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parent
CODE = ROOT / 'code'
WHEELS = ROOT / 'wheels'
INSTALLER = ROOT / 'skill.py'


def verify_payload(wheel):
    """Check that the wheel contains exactly the expected source files and bytes."""
    sources = (CODE / 'buggraph').rglob('*')
    files = {p.relative_to(CODE).as_posix(): p for p in sources
             if p.is_file() and '__pycache__' not in p.parts and p.suffix in {'.py', '.js', '.css', '.html'}}
    with ZipFile(wheel) as archive:
        names = archive.namelist()
        if not files or not names:
            raise SystemExit('Empty source tree or wheel')
        payload = {p for p in names if not p.endswith('/') and '.dist-info/' not in p}
        if payload != files.keys():
            raise SystemExit(f'Unexpected or missing wheel files: {sorted(payload ^ files.keys())}')
        for name in files:
            source = files[name]
            if source.is_symlink() or archive.read(name) != source.read_bytes():
                raise SystemExit(f'Wheel differs from source: {name}')


def main():
    """Build the wheel offline and verify or update the release and installer digest."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true', help='verify without updating the release')
    args = parser.parse_args()
    with TemporaryDirectory(dir=ROOT) as tmp:
        subprocess.run(['uv', 'build', '--wheel', '--offline', '--no-config', '--out-dir', tmp, ROOT],
                       check=True)
        wheel, = Path(tmp).glob('*.whl')
        verify_payload(wheel)
        target = WHEELS / wheel.name
        digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
        installer = INSTALLER.read_text(encoding='utf-8')
        declaration = re.compile(r"^WHEEL_SHA256 = '[0-9a-f]{64}'$", re.MULTILINE)
        if len(declaration.findall(installer)) != 1 or f"WHEEL = '{wheel.name}'" not in installer:
            raise SystemExit('Check wheel name and SHA-256 declaration in skill.py')
        updated = declaration.sub(f"WHEEL_SHA256 = '{digest}'", installer)
        if target.is_symlink() or set(WHEELS.glob('*.whl')) - {target}:
            raise SystemExit('Unexpected wheel or symlink in wheels/; check before replacing')
        if args.check:
            if installer != updated or not target.is_file() or target.read_bytes() != wheel.read_bytes():
                raise SystemExit('Stale wheel or installer hash; rebuild with build_wheel.py')
        else:
            WHEELS.mkdir(exist_ok=True)
            wheel.replace(target)
            if updated != installer:
                INSTALLER.write_text(updated, encoding='utf-8')
        print(f'{digest}  {target.name}')


if __name__ == '__main__':
    main()
