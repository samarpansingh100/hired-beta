"""Copy a stopped local installation into an empty PostgreSQL database.

The source is opened read-only, then backed up using SQLite's backup API.
Existing target data is never overwritten. Sessions are deliberately not copied.
"""
import argparse
from pathlib import Path
import sqlite3
import os

import psycopg
from hired.database import initialize_postgres


def migrate(source, backup):
    source, backup = Path(source).resolve(), Path(backup).resolve()
    if not source.is_file() or source == backup or backup.exists():
        raise ValueError("Source must exist and backup must be a new, different path")
    backup.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(source.as_uri()+"?mode=ro", uri=True) as original:
        snapshot = sqlite3.connect(backup)
        try:
            original.backup(snapshot)
        finally:
            snapshot.close()
    initialize_postgres()
    snapshot = sqlite3.connect(backup.as_uri()+"?mode=ro", uri=True)
    try:
        with psycopg.connect(os.environ["HIRED_DATABASE_URL"]) as target:
            target.execute("LOCK TABLE users,reports,sessions IN ACCESS EXCLUSIVE MODE")
            if any(target.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for table in ("users","reports","sessions")):
                raise ValueError("Target database must be empty; no data was overwritten")
            counts = {}
            columns = {
                "users":"id,username,password_salt,password_hash,created_at,credential_version",
                "reports":"id,user_id,report,roles_json,created_at,analysis_blob,resume_blob",
            }
            for table, names in columns.items():
                count = 0
                for row in snapshot.execute(f"SELECT {names} FROM {table} ORDER BY id"):
                    target.execute(f"INSERT INTO {table} ({names}) VALUES ({','.join(['%s']*len(row))})",row)
                    count += 1
                counts[table] = count
                target.execute(f"SELECT setval(pg_get_serial_sequence('{table}','id'), COALESCE(MAX(id),1), MAX(id) IS NOT NULL) FROM {table}")
            return counts
    finally:
        snapshot.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True)
    parser.add_argument("--backup", required=True)
    args = parser.parse_args()
    print(migrate(args.source,args.backup))
