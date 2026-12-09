"""Local application PostgreSQL with live, foreign Neon account tables.

Only User and CampusUser are foreign. A configured local database must fail
closed rather than silently resuming writes to the old Neon application tables.
"""
from __future__ import annotations

import os

from psycopg2.extensions import parse_dsn


ACCOUNT_TABLES = ('User', 'CampusUser')
SERVER = 'hatchery_neon_accounts'
MARKER = 'hatchery_local_storage_meta'


def configured():
    return bool(os.environ.get('HATCHERY_DATABASE_URL', '').strip())


def validate_local_dsn(dsn):
    values = parse_dsn(dsn)
    host = values.get('host', '')
    address = values.get('hostaddr', '')
    if (values.get('service') or not host or
            not (host in ('127.0.0.1', '::1', 'localhost') or host.startswith('/')) or
            (address and address not in ('127.0.0.1', '::1')) or
            ',' in host or ',' in address):
        raise ValueError('HATCHERY_DATABASE_URL must explicitly address local PostgreSQL')
    if not values.get('dbname') or not values.get('user'):
        raise ValueError('Local PostgreSQL database and user must be explicit')
    return values


def application_dsn(neon_dsn):
    local = os.environ.get('HATCHERY_DATABASE_URL', '').strip()
    if local:
        validate_local_dsn(local)
        return local
    return neon_dsn


def login_link_schema(schema):
    # PostgreSQL cannot enforce a local FK against a foreign table. Issuance and
    # redemption already validate/lock the live account, including deletion/bans.
    return schema.replace(' REFERENCES "User"(id) ON DELETE CASCADE', '') if configured() else schema


def verify_database(connection):
    """Check placement before application startup can create or change tables."""
    with connection.cursor() as cur:
        cur.execute('''SELECT c.relname, c.relkind, s.srvname
            FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
            LEFT JOIN pg_foreign_table f ON f.ftrelid=c.oid
            LEFT JOIN pg_foreign_server s ON s.oid=f.ftserver
            WHERE n.nspname='public' AND c.relname IN ('User','CampusUser')''')
        rows = cur.fetchall()
        accounts = {(r['relname'] if isinstance(r, dict) else r[0]):
                    ((r['relkind'], r['srvname']) if isinstance(r, dict) else (r[1], r[2]))
                    for r in rows}
        if not all(accounts.get(name) == ('f', SERVER) for name in ACCOUNT_TABLES):
            raise RuntimeError('Local storage requires live Neon foreign account tables; refusing startup')
        cur.execute('''SELECT count(*) AS count FROM pg_foreign_table f
            JOIN pg_class c ON c.oid=f.ftrelid JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname='public' AND c.relname NOT IN ('User','CampusUser')''')
        row = cur.fetchone()
        if (row['count'] if isinstance(row, dict) else row[0]):
            raise RuntimeError('Only the two shared account tables may use foreign storage')
        cur.execute("SELECT to_regclass('public.hatchery_local_storage_meta') AS marker")
        row = cur.fetchone()
        if not (row['marker'] if isinstance(row, dict) else row[0]):
            raise RuntimeError('Local storage migration is not complete; refusing startup')
        cur.execute('SELECT version FROM public.hatchery_local_storage_meta WHERE singleton=TRUE')
        row = cur.fetchone()
        if not row or (row['version'] if isinstance(row, dict) else row[0]) != 1:
            raise RuntimeError('Unsupported local storage migration')


def verify_configured_database(db):
    if configured():
        with db() as connection:
            verify_database(connection)
