#!/usr/bin/env python3
import hashlib
import os
import secrets
import sqlite3
import sys
import uuid
from datetime import datetime, timedelta, timezone

DB_PATH = os.environ.get("MYLLM_DB", "/data/myllm.db")


def read_secret(path: str) -> bytes:
    with open(path, "rb") as handle:
        return handle.read().strip()


KEY_PEPPER = read_secret(os.environ.get("KEY_PEPPER_FILE", "/run/secrets/key_pepper"))


def hash_key(key: str) -> str:
    return hashlib.sha256(KEY_PEPPER + key.encode()).hexdigest()


def connect() -> sqlite3.Connection:
    directory = os.path.dirname(DB_PATH)
    if directory:
        os.makedirs(directory, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS api_keys (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            key_prefix TEXT NOT NULL,
            key_hash TEXT NOT NULL UNIQUE,
            scopes TEXT NOT NULL DEFAULT 'chat',
            expires_at TEXT,
            revoked_at TEXT,
            last_used_at TEXT,
            created_at TEXT NOT NULL
        )
        """
    )
    return conn


def create(name: str, scopes: list[str], hours: int) -> None:
    key = "myllm_" + secrets.token_urlsafe(32)
    key_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc)
    expires_at = now + timedelta(hours=hours)
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO api_keys
                (id, name, key_prefix, key_hash, scopes, expires_at, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                key_id,
                name,
                key[:16],
                hash_key(key),
                ",".join(scopes),
                expires_at.isoformat(),
                now.isoformat(),
            ),
        )
    print(key)


def revoke(prefix: str) -> None:
    now = datetime.now(timezone.utc).isoformat()
    with connect() as conn:
        cur = conn.execute(
            """
            UPDATE api_keys
            SET revoked_at = ?
            WHERE key_prefix = ? AND revoked_at IS NULL
            """,
            (now, prefix),
        )
        print(f"revoked={cur.rowcount}")


def list_keys() -> None:
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT name, key_prefix, scopes, expires_at, revoked_at, last_used_at
            FROM api_keys
            ORDER BY created_at
            """
        ).fetchall()
    for row in rows:
        print(
            f"{row['name']} prefix={row['key_prefix']} scopes={row['scopes']} "
            f"expires={row['expires_at']} revoked={row['revoked_at']} "
            f"last_used={row['last_used_at']}"
        )


def main() -> None:
    if len(sys.argv) < 2:
        print("usage: create_key.py create NAME [SCOPES] [HOURS] | revoke PREFIX | list")
        raise SystemExit(2)

    command = sys.argv[1]
    if command == "create":
        if len(sys.argv) < 3:
            raise SystemExit("create requires a name")
        name = sys.argv[2]
        scopes = sys.argv[3].split(",") if len(sys.argv) > 3 else ["chat"]
        hours = int(sys.argv[4]) if len(sys.argv) > 4 else 72
        create(name, scopes, hours)
    elif command == "revoke":
        if len(sys.argv) < 3:
            raise SystemExit("revoke requires a key prefix")
        revoke(sys.argv[2])
    elif command == "list":
        list_keys()
    else:
        raise SystemExit(f"unknown command: {command}")


if __name__ == "__main__":
    main()
