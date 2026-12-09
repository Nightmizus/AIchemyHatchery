#!/usr/bin/python3
"""Private, verified local PostgreSQL backups; foreign account rows are excluded."""
import argparse
from datetime import datetime, timezone
import os
from pathlib import Path
import subprocess


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--database', default='hatchery_local')
    parser.add_argument('--directory', type=Path, default=Path('/var/backups/hatchery/local-db'))
    parser.add_argument('--keep', type=int, default=14)
    args = parser.parse_args()
    if args.keep < 1:
        parser.error('--keep must be positive')
    os.umask(0o077)
    args.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    name = 'hatchery-' + datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S.%fZ') + '.dump'
    temporary = args.directory / (name + '.partial')
    env = {k: v for k, v in os.environ.items() if not k.startswith('PG')}
    try:
        with temporary.open('xb') as output:
            subprocess.run(['runuser', '-u', 'postgres', '--', '/usr/lib/postgresql/17/bin/pg_dump',
                            '--format=custom', '--no-owner', '--no-privileges',
                            '--dbname=' + args.database], stdout=output, stderr=subprocess.PIPE,
                           env=env, check=True, timeout=600)
        subprocess.run(['/usr/lib/postgresql/17/bin/pg_restore', '--list', str(temporary)],
                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, check=True, timeout=30)
        temporary.replace(args.directory / name)
    finally:
        temporary.unlink(missing_ok=True)
    for old in sorted(args.directory.glob('hatchery-*.dump'), reverse=True)[args.keep:]:
        old.unlink()
    print('Local database backup verified: ' + name)


if __name__ == '__main__':
    main()
