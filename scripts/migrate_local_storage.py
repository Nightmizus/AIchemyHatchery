"""Copy Hatchery tables to fresh local PostgreSQL; leave shared accounts on Neon.

Run with application writers stopped. Source transactions are READ ONLY. Source
tables are retained for rollback; this tool never deletes or modifies them.
Passwords are supplied through private configuration/PG environment, not argv.
"""
from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import psycopg2
from psycopg2 import sql
from psycopg2.extensions import make_dsn, parse_dsn

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import local_storage


def read_configuration(path):
    values = {}
    for line in Path(path).read_text().splitlines():
        line = line.strip()
        if line and not line.startswith('#') and '=' in line:
            key, value = line.split('=', 1)
            values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def direct_source_dsn(dsn):
    # postgres_fdw sets session GUCs (notably search_path). Give it a dedicated
    # direct Neon connection rather than leaking that state through PgBouncer.
    values = parse_dsn(dsn)
    host = values.get('host', '')
    if host.lower().endswith('.neon.tech') and '-pooler.' in host.lower():
        values['host'] = host.lower().replace('-pooler.', '.', 1)
        return make_dsn(**values)
    return dsn


def pg_environment(dsn):
    # Clear inherited connection parameters so neither the shell nor a sibling
    # project can redirect pg_dump/pg_restore or turn on SQL logging.
    env = {k: v for k, v in os.environ.items() if not k.startswith('PG')}
    mapping = {'host': 'PGHOST', 'hostaddr': 'PGHOSTADDR', 'port': 'PGPORT',
               'dbname': 'PGDATABASE', 'user': 'PGUSER', 'password': 'PGPASSWORD',
               'sslmode': 'PGSSLMODE', 'sslrootcert': 'PGSSLROOTCERT',
               'sslcert': 'PGSSLCERT', 'sslkey': 'PGSSLKEY',
               'channel_binding': 'PGCHANNELBINDING'}
    for key, value in parse_dsn(dsn).items():
        if key in mapping:
            env[mapping[key]] = value
        elif key not in ('application_name', 'connect_timeout', 'options'):
            raise ValueError('Unsupported PostgreSQL connection option: ' + key)
    env.update(PGAPPNAME='hatchery-local-storage-migration', PGCONNECT_TIMEOUT='10')
    return env


def pg_run(binary, arguments, dsn, *, capture=False):
    result = subprocess.run([str(binary), *arguments], env=pg_environment(dsn),
                            capture_output=True, timeout=600)
    if result.returncode:
        # Never print libpq diagnostics: they can contain private SQL/config.
        raise RuntimeError(Path(binary).name + ' failed; migration was not activated')
    return result.stdout.decode() if capture else None


def foreign_accounts(connection, source_dsn):
    source_dsn = direct_source_dsn(source_dsn)
    options = parse_dsn(source_dsn)
    if not options.get('host') or not options.get('dbname') or not options.get('user'):
        raise ValueError('Source database host, database and user must be explicit')
    # IMPORT FOREIGN SCHEMA references account enum types by name, but does not
    # import their definitions. Copy only type metadata, never account rows.
    with closing(psycopg2.connect(source_dsn, connect_timeout=10)) as source:
        source.set_session(readonly=True)
        with source.cursor() as cur:
            cur.execute('''SELECT n.nspname,t.typname,array_agg(e.enumlabel ORDER BY e.enumsortorder)
                FROM pg_type t JOIN pg_namespace n ON n.oid=t.typnamespace
                JOIN pg_enum e ON e.enumtypid=t.oid
                WHERE t.oid IN (SELECT a.atttypid FROM pg_attribute a
                    JOIN pg_class c ON c.oid=a.attrelid
                    JOIN pg_namespace cn ON cn.oid=c.relnamespace
                    WHERE cn.nspname='public' AND c.relname=ANY(%s) AND a.attnum>0 AND NOT a.attisdropped)
                GROUP BY n.nspname,t.typname ORDER BY n.nspname,t.typname''',
                        (list(local_storage.ACCOUNT_TABLES),))
            enums = cur.fetchall()
        source.rollback()
    with connection.cursor() as cur:
        for namespace, name, labels in enums:
            cur.execute(sql.SQL('CREATE TYPE {} AS ENUM ({})').format(
                sql.Identifier(namespace, name), sql.SQL(', ').join(map(sql.Literal, labels))))
        cur.execute('CREATE EXTENSION IF NOT EXISTS postgres_fdw')
        server_options = {k: options[k] for k in ('host', 'port', 'dbname', 'sslmode',
                          'sslrootcert', 'channel_binding') if k in options}
        server_options['connect_timeout'] = '5'
        cur.execute(sql.SQL('CREATE SERVER {} FOREIGN DATA WRAPPER postgres_fdw OPTIONS ({})').format(
            sql.Identifier(local_storage.SERVER),
            sql.SQL(', ').join(sql.SQL('{} {}').format(sql.Identifier(k), sql.Literal(v))
                              for k, v in server_options.items())))
        mapping = {'user': options['user']}
        if options.get('password'):
            mapping['password'] = options['password']
        cur.execute(sql.SQL('CREATE USER MAPPING FOR CURRENT_USER SERVER {} OPTIONS ({})').format(
            sql.Identifier(local_storage.SERVER),
            sql.SQL(', ').join(sql.SQL('{} {}').format(sql.Identifier(k), sql.Literal(v))
                              for k, v in mapping.items())))
        cur.execute(sql.SQL("IMPORT FOREIGN SCHEMA public LIMIT TO ({}) FROM SERVER {} INTO public "
                            "OPTIONS (import_default 'true')").format(
            sql.SQL(', ').join(map(sql.Identifier, local_storage.ACCOUNT_TABLES)),
            sql.Identifier(local_storage.SERVER)))
    connection.commit()


class DigestWriter:
    def __init__(self):
        self.hash = hashlib.sha256()

    def write(self, data):
        self.hash.update(data.encode() if isinstance(data, str) else data)


def table_fingerprint(connection, table):
    with connection.cursor() as cur:
        cur.execute(sql.SQL('SELECT count(*) FROM public.{}').format(sql.Identifier(table)))
        count = cur.fetchone()[0]
        writer = DigestWriter()
        query = sql.SQL('COPY (SELECT row_to_json(t)::text AS data FROM public.{} t '
                        'ORDER BY row_to_json(t)::text COLLATE "C") TO STDOUT').format(sql.Identifier(table))
        cur.copy_expert(query.as_string(connection), writer)
        return {'rows': count, 'sha256': writer.hash.hexdigest()}


def migrate(source_dsn, target_dsn, backup_dir, pg_bin):
    source_dsn = direct_source_dsn(source_dsn)
    local_storage.validate_local_dsn(target_dsn)
    # Identical destinations (even with different users) cannot be a migration.
    a, b = parse_dsn(source_dsn), parse_dsn(target_dsn)
    if all(a.get(k, '') == b.get(k, '') for k in ('host', 'hostaddr', 'port', 'dbname')):
        raise ValueError('Source and target must be separate databases')
    backup = Path(backup_dir)
    backup.mkdir(parents=True, exist_ok=False, mode=0o700)
    old_umask = os.umask(0o077)
    try:
        return _migrate(source_dsn, target_dsn, backup, Path(pg_bin))
    finally:
        os.umask(old_umask)


def _migrate(source_dsn, target_dsn, backup, pg_bin):
    with closing(psycopg2.connect(source_dsn, connect_timeout=10)) as source, \
            closing(psycopg2.connect(target_dsn, connect_timeout=10)) as target:
        source.set_session(isolation_level='REPEATABLE READ', readonly=True)
        with source.cursor() as cur:
            cur.execute("SET LOCAL TIME ZONE 'UTC'")
            cur.execute("SELECT relname FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
                        "WHERE n.nspname='public' AND c.relkind IN ('r','p') ORDER BY relname")
            tables = [r[0] for r in cur.fetchall() if
                      (r[0].startswith('hatchery_') and r[0] != local_storage.MARKER)
                      or r[0] in ('console_sessions', 'email_verifications')]
            if 'hatchery_ai_jobs' not in tables:
                raise ValueError('Source is not an initialized Hatchery application database')
            cur.execute("SELECT count(*) FROM public.hatchery_ai_jobs WHERE status IN ('queued','running')")
            if cur.fetchone()[0]:
                raise ValueError('Drain queued/running AI tasks before migrating')
            cur.execute('SELECT pg_export_snapshot()')
            snapshot = cur.fetchone()[0]
            # A local FK cannot target live foreign accounts. Runtime operations
            # continue checking the current account and taking remote row locks.
            cur.execute('''SELECT conname FROM pg_constraint WHERE contype='f'
                AND confrelid IN ('public."User"'::regclass,'public."CampusUser"'::regclass)
                AND conrelid IN (SELECT oid FROM pg_class WHERE relname=ANY(%s))''', (tables,))
            foreign_keys = {r[0] for r in cur.fetchall()}
        with target.cursor() as cur:
            cur.execute("SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
                        "WHERE n.nspname='public' AND c.relkind IN ('r','p','f','v','m','S')")
            if cur.fetchone()[0]:
                raise ValueError('Target database must be fresh and empty; existing data is never overwritten')
        target.commit()
        dump = backup / 'hatchery-before-local.dump'
        pg_run(pg_bin / 'pg_dump', ['--format=custom', '--no-owner', '--no-privileges',
               '--snapshot=' + snapshot, '--file=' + str(dump),
               *['--table=public.' + table for table in tables]], source_dsn)
        listing = pg_run(pg_bin / 'pg_restore', ['--list', str(dump)], target_dsn, capture=True)
        kept, skipped = [], []
        for line in listing.splitlines():
            exclude = (' FK CONSTRAINT ' in line and any(k in line.split() for k in foreign_keys))
            # The old Neon-only origin fence intentionally stays on the source.
            exclude = exclude or (' TRIGGER ' in line and 'hatchery_active_origin' in line.split())
            if exclude:
                skipped.append(line)
            else:
                kept.append(line)
        restore_list = backup / 'restore.list'
        restore_list.write_text('\n'.join(kept) + '\n')
        foreign_accounts(target, source_dsn)
        pg_run(pg_bin / 'pg_restore', ['--no-owner', '--no-privileges', '--single-transaction',
               '--exit-on-error', '--use-list=' + str(restore_list),
               '--dbname=' + parse_dsn(target_dsn)['dbname'], str(dump)], target_dsn)
        with target.cursor() as cur:
            cur.execute("SET TIME ZONE 'UTC'")
        fingerprints = {}
        for table in tables:
            before, after = table_fingerprint(source, table), table_fingerprint(target, table)
            if before != after:
                raise RuntimeError('Data verification failed for ' + table + '; source remains unchanged')
            fingerprints[table] = after
        with source.cursor() as cur:
            cur.execute('''SELECT DISTINCT s.relname FROM pg_class s
                JOIN pg_depend d ON d.objid=s.oid
                JOIN pg_class t ON t.oid=d.refobjid
                JOIN pg_namespace n ON n.oid=s.relnamespace
                WHERE s.relkind='S' AND n.nspname='public' AND t.relname=ANY(%s)
                AND d.deptype IN ('a','i')''', (tables,))
            sequences = [r[0] for r in cur.fetchall()]
        for name in sequences:
            values = []
            for connection in (source, target):
                with connection.cursor() as cur:
                    cur.execute(sql.SQL('SELECT last_value,is_called FROM public.{}').format(sql.Identifier(name)))
                    values.append(cur.fetchone())
            if values[0] != values[1]:
                raise RuntimeError('Sequence verification failed for ' + name)
        with target.cursor() as cur:
            # Source generation and local writes are deliberately separate. This
            # marker is written only after every row has been checked.
            cur.execute('''CREATE TABLE public.hatchery_local_storage_meta (
                singleton BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK(singleton),
                version INTEGER NOT NULL, migrated_at TIMESTAMPTZ NOT NULL DEFAULT now())''')
            cur.execute('INSERT INTO public.hatchery_local_storage_meta(singleton,version) VALUES(TRUE,1)')
        local_storage.verify_database(target)
        target.commit()
        report = {'version': 1, 'status': 'verified', 'account_tables': list(local_storage.ACCOUNT_TABLES),
                  'local_tables': fingerprints, 'source_modified': False,
                  'dump_sha256': hashlib.sha256(dump.read_bytes()).hexdigest(),
                  'verified_sequences': sorted(sequences),
                  'omitted_account_foreign_keys': sorted(foreign_keys),
                  'omitted_restore_entries': skipped}
        (backup / 'verification.json').write_text(json.dumps(report, ensure_ascii=False, indent=2))
        source.rollback()
        return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-env-file', type=Path, required=True)
    parser.add_argument('--target-env-file', type=Path, required=True)
    parser.add_argument('--backup-dir', type=Path, required=True)
    parser.add_argument('--pg-bin', type=Path, required=True)
    args = parser.parse_args()
    source = read_configuration(args.source_env_file).get('NEON_DATABASE_URL', '')
    target = read_configuration(args.target_env_file).get('HATCHERY_DATABASE_URL', '')
    try:
        report = migrate(source, target, args.backup_dir, args.pg_bin)
    except Exception as exc:
        print('Migration failed (' + type(exc).__name__ + '); not activated. Source data retained.', file=sys.stderr)
        return 1
    print(json.dumps({'status': report['status'], 'tables': len(report['local_tables']),
                      'rows': sum(t['rows'] for t in report['local_tables'].values()),
                      'accounts': 'live foreign tables on Neon', 'source_modified': False}))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
