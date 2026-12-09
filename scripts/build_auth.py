"""Build/check the served login script. Prerequisite: npm install -g terser@5.46.1.

Readable source stays in frontend/auth.js. No eval, source map or embedded secret;
identifier mangling only discourages casual inspection, it is not a security boundary.
"""
import argparse
from pathlib import Path
import subprocess


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true')
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(['terser', str(root / 'frontend/auth.js'), '--compress', 'passes=2',
                             '--mangle', 'toplevel', '--ecma', '2020', '--comments', 'false'],
                            check=True, capture_output=True)
    target = root / 'frontend/auth.min.js'
    if args.check:
        if not target.exists() or target.read_bytes() != result.stdout:
            raise SystemExit('auth.min.js is stale; run python3 scripts/build_auth.py')
        print('auth.min.js matches source')
    else:
        target.write_bytes(result.stdout)
        print('Built frontend/auth.min.js')


if __name__ == '__main__':
    main()
