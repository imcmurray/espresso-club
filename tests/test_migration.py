"""Opening a database that predates ledger.payment_hash (AC 24)."""

from __future__ import annotations

import sqlite3

from db import Database

OLD_SCHEMA = """
CREATE TABLE users (
    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
    nfc_uid TEXT UNIQUE, lnbits_wallet_id TEXT NOT NULL,
    lnbits_admin_key TEXT NOT NULL, lnbits_invoice_key TEXT NOT NULL,
    slack_user_id TEXT, created_at INTEGER NOT NULL);
CREATE TABLE ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id),
    kind TEXT NOT NULL CHECK (kind IN ('purchase','topup','adjustment')),
    drink_id TEXT, amount_sats INTEGER NOT NULL, amount_usd REAL NOT NULL,
    balance_after_sats INTEGER, timestamp INTEGER NOT NULL, meta TEXT);
INSERT INTO users VALUES (1,'Ann','c','w','a','i',NULL,1);
"""

METAS = [
    '{"payment_hash": "h1"}',        # 1: holds h1
    '{"payment_hash": "h1"}',        # 2: duplicate
    '{not json',                     # 3: malformed
    '{"payment_hash": "h1"}',        # 4: duplicate
    '{"payment_hash": "h2"}',        # 5
    '{"payment_hash": ""}',          # 6
    '{"payment_hash": 7}',           # 7
    '["payment_hash"]',              # 8
    None,                            # 9
]


def _dump(path):
    conn = sqlite3.connect(path)
    try:
        return list(conn.iterdump())
    finally:
        conn.close()


def test_old_database_migrates_and_reopens_unchanged(tmp_path):
    path = str(tmp_path / "old.sqlite3")
    conn = sqlite3.connect(path)
    conn.executescript(OLD_SCHEMA)
    conn.executemany(
        "INSERT INTO ledger (user_id, kind, amount_sats, amount_usd, "
        "timestamp, meta) VALUES (1,'topup',100,0.05,1,?)",
        [(m,) for m in METAS])
    conn.commit()
    conn.close()

    Database(path)

    conn = sqlite3.connect(path)
    rows = conn.execute(
        "SELECT id, payment_hash, meta FROM ledger ORDER BY id").fetchall()
    indexes = {r[1]: r[2] for r in conn.execute("PRAGMA index_list(ledger)")}
    conn.close()

    assert [r[2] for r in rows] == METAS
    assert {r[0]: r[1] for r in rows if r[1] is not None} == {1: "h1", 5: "h2"}
    assert indexes["idx_ledger_payment_hash"] == 1   # unique

    before = _dump(path)
    db = Database(path)
    assert _dump(path) == before
    # The tolerated bad rows must not break the dashboard's queries.
    assert len(db.recent_global()) == len(METAS)
    assert db.unresolved_payments() == []


def test_fresh_database_has_the_unique_index(tmp_path):
    path = str(tmp_path / "new.sqlite3")
    Database(path)
    conn = sqlite3.connect(path)
    indexes = {r[1]: r[2] for r in conn.execute("PRAGMA index_list(ledger)")}
    conn.close()
    assert indexes["idx_ledger_payment_hash"] == 1
