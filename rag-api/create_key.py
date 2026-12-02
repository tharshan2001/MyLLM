#!/usr/bin/env python3
import hashlib
import os
import secrets
import sys
import uuid
from datetime import datetime, timedelta, timezone

import psycopg


def read_secret(path: str) -> bytes:
    with open(path, "rb") as handle:
        return handle.read().strip()


DB_DSN = os.environ["DB_DSN"]
KEY_PEPPER = read_secret(os.environ.get("KEY_PEPPER_FILE", "/run/secrets/key_pepper"))


def hash_key(key: str) -> str:
    return hashlib.sha256(KEY_PEPPER + key.encode()).hexdigest()


def connect():
    return psycopg.connect(DB_DSN)


def create(name: str, scopes: list[str], hours: int) -> None:
    key = "ebee_" + secrets.token_urlsafe(32)
    key_id = uuid.uuid4()
    expires_at = datetime.now(timezone.utc) + timedelta(hours=hours)
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO api_keys
                (id, name, key_prefix, key_hash, scopes, expires_at)
            VALUES (%s, %s, %s, %s, %s, %s)
            """,
            (key_id, name, key[:12], hash_key(key), scopes, expires_at),
        )
    print(key)


def revoke(prefix: str) -> None:
    with connect() as conn:
        cur = conn.execute(
            """
            UPDATE api_keys
            SET revoked_at = now()
            WHERE key_prefix = %s AND revoked_at IS NULL
            """,
            (prefix,),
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
            f"{row[0]} prefix={row[1]} scopes={','.join(row[2])} "
            f"expires={row[3]} revoked={row[4]} last_used={row[5]}"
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
        scopes = sys.argv[3].split(",") if len(sys.argv) > 3 else ["chat", "retrieve"]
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
