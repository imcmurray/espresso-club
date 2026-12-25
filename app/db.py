"""SQLite-backed storage for users and the drink ledger.

Balances are *not* stored here — they're authoritative in LNbits. We re-fetch
on demand. The ledger is for analytics, leaderboards, and audit ("show me every
drink Sarah bought last month").
"""

from __future__ import annotations

import dataclasses
import json
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator


SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    nfc_uid TEXT UNIQUE,
    lnbits_wallet_id TEXT NOT NULL,
    lnbits_user_id TEXT,
    lnbits_admin_key TEXT NOT NULL,
    lnbits_invoice_key TEXT NOT NULL,
    slack_user_id TEXT,
    created_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_users_nfc_uid ON users(nfc_uid);
CREATE INDEX IF NOT EXISTS idx_users_slack ON users(slack_user_id);

CREATE TABLE IF NOT EXISTS ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id),
    kind TEXT NOT NULL CHECK (kind IN ('purchase','topup','adjustment')),
    drink_id TEXT,
    amount_sats INTEGER NOT NULL,
    amount_usd REAL NOT NULL,
    balance_after_sats INTEGER,
    timestamp INTEGER NOT NULL,
    meta TEXT,
    payment_hash TEXT
);

CREATE INDEX IF NOT EXISTS idx_ledger_user_ts ON ledger(user_id, timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_ledger_kind ON ledger(kind);

CREATE TABLE IF NOT EXISTS drinks (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    emoji TEXT NOT NULL DEFAULT '',
    price_usd REAL NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    sort_order INTEGER NOT NULL DEFAULT 0,
    active INTEGER NOT NULL DEFAULT 1
);

CREATE INDEX IF NOT EXISTS idx_drinks_active_sort ON drinks(active, sort_order);

CREATE TABLE IF NOT EXISTS gifts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sender_user_id INTEGER NOT NULL REFERENCES users(id),
    recipient_user_id INTEGER NOT NULL REFERENCES users(id),
    drink_id TEXT,
    drink_name TEXT,
    amount_sats INTEGER NOT NULL,
    amount_usd REAL NOT NULL,
    timestamp INTEGER NOT NULL,
    acknowledged_at INTEGER
);

CREATE INDEX IF NOT EXISTS idx_gifts_recipient_unack
    ON gifts(recipient_user_id, acknowledged_at);
"""


@dataclass
class User:
    id: int
    name: str
    nfc_uid: str | None
    lnbits_wallet_id: str
    lnbits_user_id: str | None
    lnbits_admin_key: str
    lnbits_invoice_key: str
    slack_user_id: str | None
    created_at: int

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "User":
        # Defensive: handle older rows missing the lnbits_user_id column,
        # which we added after some users had already been created. SQLite
        # will return None for missing columns when the schema is migrated
        # via ADD COLUMN; for very old DBs that still need the migration
        # to run, the row.keys() check below also guards.
        cols = set(row.keys())
        return cls(
            id=row["id"], name=row["name"], nfc_uid=row["nfc_uid"],
            lnbits_wallet_id=row["lnbits_wallet_id"],
            lnbits_user_id=row["lnbits_user_id"] if "lnbits_user_id" in cols else None,
            lnbits_admin_key=row["lnbits_admin_key"],
            lnbits_invoice_key=row["lnbits_invoice_key"],
            slack_user_id=row["slack_user_id"],
            created_at=row["created_at"],
        )


@dataclass
class Drink:
    id: str
    name: str
    emoji: str
    price_usd: float
    description: str
    sort_order: int
    active: bool

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "Drink":
        return cls(
            id=row["id"], name=row["name"], emoji=row["emoji"],
            price_usd=row["price_usd"], description=row["description"],
            sort_order=row["sort_order"], active=bool(row["active"]),
        )


@dataclass
class Gift:
    id: int
    sender_user_id: int
    recipient_user_id: int
    drink_id: str | None
    drink_name: str | None
    amount_sats: int
    amount_usd: float
    timestamp: int
    acknowledged_at: int | None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "Gift":
        # Filter to declared fields so SELECT g.*, u.name AS sender_name (which
        # adds an extra "sender_name" column) doesn't crash __init__.
        fields = {f.name for f in dataclasses.fields(cls)}
        return cls(**{k: row[k] for k in row.keys() if k in fields})


@dataclass
class LedgerEntry:
    id: int
    user_id: int
    kind: str
    drink_id: str | None
    amount_sats: int
    amount_usd: float
    balance_after_sats: int | None
    timestamp: int
    meta: dict
    payment_hash: str | None = None


class Database:
    def __init__(self, path: str):
        self.path = path
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _init_schema(self) -> None:
        with self.connect() as conn:
            conn.executescript(SCHEMA)
            # Idempotent column adds for existing DBs that predate a column.
            # SQLite has no IF NOT EXISTS for ADD COLUMN, so try/except.
            for sql in [
                "ALTER TABLE users ADD COLUMN lnbits_user_id TEXT",
                "ALTER TABLE ledger ADD COLUMN payment_hash TEXT",
            ]:
                try:
                    conn.execute(sql)
                except sqlite3.OperationalError:
                    pass
            self._backfill_payment_hashes(conn)
            # Not in SCHEMA: an old table only has the column after the ALTER.
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_ledger_payment_hash "
                "ON ledger(payment_hash)"
            )

    @staticmethod
    def _backfill_payment_hashes(conn: sqlite3.Connection) -> None:
        """Copy meta.payment_hash into the column. The lowest id wins a
        duplicated hash; the other rows are kept with a null column."""
        taken = {r["payment_hash"] for r in conn.execute(
            "SELECT payment_hash FROM ledger WHERE payment_hash IS NOT NULL")}
        rows = conn.execute(
            "SELECT id, meta FROM ledger "
            "WHERE payment_hash IS NULL AND meta IS NOT NULL ORDER BY id"
        ).fetchall()
        for row in rows:
            value = _load_meta(row["meta"]).get("payment_hash")
            if not isinstance(value, str) or not value or value in taken:
                continue
            conn.execute("UPDATE ledger SET payment_hash = ? WHERE id = ?",
                         (value, row["id"]))
            taken.add(value)

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    # -- users ---------------------------------------------------------------

    def create_user(
        self,
        *,
        name: str,
        lnbits_wallet_id: str,
        lnbits_admin_key: str,
        lnbits_invoice_key: str,
        lnbits_user_id: str | None = None,
        nfc_uid: str | None = None,
        slack_user_id: str | None = None,
    ) -> User:
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO users (name, nfc_uid, lnbits_wallet_id, lnbits_user_id,
                    lnbits_admin_key, lnbits_invoice_key, slack_user_id, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (name, nfc_uid, lnbits_wallet_id, lnbits_user_id,
                 lnbits_admin_key, lnbits_invoice_key, slack_user_id, int(time.time())),
            )
            user_id = cur.lastrowid
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            return User.from_row(row)

    def get_user(self, user_id: int) -> User | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            return User.from_row(row) if row else None

    def get_user_by_nfc(self, nfc_uid: str) -> User | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM users WHERE nfc_uid = ?", (nfc_uid,)).fetchone()
            return User.from_row(row) if row else None

    def get_user_by_slack(self, slack_user_id: str) -> User | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE slack_user_id = ?", (slack_user_id,)
            ).fetchone()
            return User.from_row(row) if row else None

    def assign_nfc(self, user_id: int, nfc_uid: str) -> None:
        with self.connect() as conn:
            conn.execute("UPDATE users SET nfc_uid = ? WHERE id = ?", (nfc_uid, user_id))

    def list_users(self) -> list[User]:
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM users ORDER BY name").fetchall()
            return [User.from_row(r) for r in rows]

    # -- ledger --------------------------------------------------------------

    def record(
        self,
        *,
        user_id: int,
        kind: str,
        amount_sats: int,
        amount_usd: float,
        drink_id: str | None = None,
        balance_after_sats: int | None = None,
        meta: dict | None = None,
        payment_hash: str | None = None,
    ) -> int:
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO ledger (user_id, kind, drink_id, amount_sats, amount_usd,
                    balance_after_sats, timestamp, meta, payment_hash)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (user_id, kind, drink_id, amount_sats, amount_usd,
                 balance_after_sats, int(time.time()),
                 json.dumps(meta) if meta else None, payment_hash),
            )
            return cur.lastrowid

    def settle_entry(self, entry_id: int, *, kind: str, meta: dict,
                     amount_sats: int | None = None,
                     amount_usd: float | None = None,
                     payment_hash: str | None = None) -> None:
        """Update a row once its outcome is known. None leaves a column as
        it was; meta is replaced."""
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE ledger
                   SET kind = ?, meta = ?,
                       amount_sats = COALESCE(?, amount_sats),
                       amount_usd = COALESCE(?, amount_usd),
                       payment_hash = COALESCE(?, payment_hash)
                 WHERE id = ?
                """,
                (kind, json.dumps(meta) if meta else None, amount_sats,
                 amount_usd, payment_hash, entry_id),
            )

    def set_balance_after(self, entry_id: int, balance_sats: int) -> None:
        with self.connect() as conn:
            conn.execute("UPDATE ledger SET balance_after_sats = ? WHERE id = ?",
                         (balance_sats, entry_id))

    def complete_gift(self, entry_id: int, *, sender: User, recipient: User,
                      drink: Drink, amount_sats: int, payment_hash: str) -> None:
        """Record a paid gift in one transaction: the sender's write-ahead
        row, the gift itself and the recipient's row."""
        now = int(time.time())
        with self.connect() as conn:
            row = conn.execute("SELECT meta FROM ledger WHERE id = ?",
                               (entry_id,)).fetchone()
            sent_meta = {
                **_load_meta(row["meta"]),
                "event": "gift_sent",
                "recipient_user_id": recipient.id,
                "recipient_name": recipient.name,
                "drink_name": drink.name,
            }
            conn.execute(
                "UPDATE ledger SET kind = 'adjustment', meta = ?, "
                "payment_hash = ? WHERE id = ?",
                (json.dumps(sent_meta), payment_hash, entry_id),
            )
            conn.execute(
                """
                INSERT INTO gifts (sender_user_id, recipient_user_id,
                    drink_id, drink_name, amount_sats, amount_usd, timestamp)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (sender.id, recipient.id, drink.id, drink.name,
                 amount_sats, drink.price_usd, now),
            )
            conn.execute(
                """
                INSERT INTO ledger (user_id, kind, drink_id, amount_sats,
                    amount_usd, timestamp, meta)
                VALUES (?, 'adjustment', ?, ?, ?, ?, ?)
                """,
                (recipient.id, drink.id, amount_sats, drink.price_usd, now,
                 json.dumps({"event": "gift_received",
                             "sender_user_id": sender.id,
                             "sender_name": sender.name,
                             "drink_name": drink.name})),
            )

    def record_topup(self, *, user_id: int, payment_hash: str,
                     amount_sats: int, amount_usd: float,
                     balance_after_sats: int | None) -> LedgerEntry:
        """Record a top-up once per payment hash. Returns whichever row holds
        the hash, which may not be a top-up or belong to this user."""
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO ledger (user_id, kind, amount_sats, amount_usd,
                    balance_after_sats, timestamp, meta, payment_hash)
                VALUES (?, 'topup', ?, ?, ?, ?, ?, ?)
                ON CONFLICT(payment_hash) DO NOTHING
                """,
                (user_id, amount_sats, amount_usd, balance_after_sats,
                 int(time.time()),
                 json.dumps({"payment_hash": payment_hash}), payment_hash),
            )
            row = conn.execute("SELECT * FROM ledger WHERE payment_hash = ?",
                               (payment_hash,)).fetchone()
            return _to_entry(row)

    def is_first_topup(self, user_id: int, payment_hash: str) -> bool:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT payment_hash FROM ledger "
                "WHERE user_id = ? AND kind = 'topup' "
                "ORDER BY timestamp, id LIMIT 1",
                (user_id,),
            ).fetchone()
            return bool(row) and row["payment_hash"] == payment_hash

    def unresolved_payments(self) -> list[tuple[LedgerEntry, str]]:
        """Refunds owed, payments to check and paid drinks not confirmed
        served, with user names, newest first."""
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT l.*, u.name AS user_name FROM ledger l
                JOIN users u ON u.id = l.user_id
                WHERE l.kind = 'adjustment'
                ORDER BY l.timestamp DESC, l.id DESC
                """
            ).fetchall()
        entries = [(_to_entry(r), r["user_name"]) for r in rows]
        return [(e, n) for e, n in entries
                if e.meta.get("event") in ("refund_owed", "payment_unknown",
                                           "delivery_unconfirmed")]

    def recent_for_user(self, user_id: int, limit: int = 20) -> list[LedgerEntry]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM ledger WHERE user_id = ? "
                "ORDER BY timestamp DESC, id DESC LIMIT ?",
                (user_id, limit),
            ).fetchall()
            return [_to_entry(r) for r in rows]

    def recent_global(self, limit: int = 50) -> list[tuple[LedgerEntry, str]]:
        """Return recent entries paired with the user's name."""
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT l.*, u.name AS user_name FROM ledger l
                JOIN users u ON u.id = l.user_id
                ORDER BY l.timestamp DESC, l.id DESC LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [(_to_entry(r), r["user_name"]) for r in rows]

    # -- drinks --------------------------------------------------------------

    def list_drinks(self, *, active_only: bool = True) -> list[Drink]:
        sql = ("SELECT * FROM drinks "
               + ("WHERE active = 1 " if active_only else "")
               + "ORDER BY sort_order, name")
        with self.connect() as conn:
            rows = conn.execute(sql).fetchall()
            return [Drink.from_row(r) for r in rows]

    def get_drink(self, drink_id: str) -> Drink | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM drinks WHERE id = ?", (drink_id,)
            ).fetchone()
            return Drink.from_row(row) if row else None

    def create_drink(self, drink: Drink) -> Drink:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO drinks (id, name, emoji, price_usd, description,
                    sort_order, active)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (drink.id, drink.name, drink.emoji, drink.price_usd,
                 drink.description, drink.sort_order, int(drink.active)),
            )
        return drink

    def update_drink(self, drink_id: str, *, name: str, emoji: str,
                      price_usd: float, description: str,
                      sort_order: int, active: bool) -> Drink | None:
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE drinks
                   SET name = ?, emoji = ?, price_usd = ?, description = ?,
                       sort_order = ?, active = ?
                 WHERE id = ?
                """,
                (name, emoji, price_usd, description, sort_order,
                 int(active), drink_id),
            )
        return self.get_drink(drink_id)

    def soft_delete_drink(self, drink_id: str) -> None:
        with self.connect() as conn:
            conn.execute("UPDATE drinks SET active = 0 WHERE id = ?", (drink_id,))

    def count_drinks(self) -> int:
        with self.connect() as conn:
            row = conn.execute("SELECT COUNT(*) AS n FROM drinks").fetchone()
            return int(row["n"])

    def seed_drinks(self, drinks: list[Drink]) -> None:
        """Bulk-insert. Used on first boot when the drinks table is empty."""
        with self.connect() as conn:
            conn.executemany(
                """
                INSERT OR IGNORE INTO drinks (id, name, emoji, price_usd,
                    description, sort_order, active)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                [(d.id, d.name, d.emoji, d.price_usd, d.description,
                  d.sort_order, int(d.active)) for d in drinks],
            )

    # -- gifts ---------------------------------------------------------------

    def create_gift(self, *, sender_user_id: int, recipient_user_id: int,
                     drink_id: str | None, drink_name: str | None,
                     amount_sats: int, amount_usd: float) -> Gift:
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO gifts (sender_user_id, recipient_user_id,
                    drink_id, drink_name, amount_sats, amount_usd, timestamp)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (sender_user_id, recipient_user_id, drink_id, drink_name,
                 amount_sats, amount_usd, int(time.time())),
            )
            row = conn.execute("SELECT * FROM gifts WHERE id = ?",
                                (cur.lastrowid,)).fetchone()
            return Gift.from_row(row)

    def unacknowledged_gifts_for(self, recipient_user_id: int) -> list[tuple[Gift, str]]:
        """Gifts the recipient hasn't seen yet, paired with sender names."""
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT g.*, u.name AS sender_name
                FROM gifts g JOIN users u ON u.id = g.sender_user_id
                WHERE g.recipient_user_id = ? AND g.acknowledged_at IS NULL
                ORDER BY g.timestamp ASC
                """,
                (recipient_user_id,),
            ).fetchall()
            return [(Gift.from_row(r), r["sender_name"]) for r in rows]

    def acknowledge_gifts_for(self, recipient_user_id: int) -> int:
        """Mark all unacknowledged gifts as seen. Returns count acknowledged."""
        with self.connect() as conn:
            cur = conn.execute(
                """
                UPDATE gifts SET acknowledged_at = ?
                WHERE recipient_user_id = ? AND acknowledged_at IS NULL
                """,
                (int(time.time()), recipient_user_id),
            )
            return cur.rowcount

    # -- analytics -----------------------------------------------------------

    def leaderboard(self, since_ts: int) -> list[tuple[str, int, int]]:
        """Top spenders since `since_ts`. Returns (name, drinks, sats_spent)."""
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT u.name, COUNT(*) AS drinks, SUM(l.amount_sats) AS sats
                FROM ledger l JOIN users u ON u.id = l.user_id
                WHERE l.kind = 'purchase' AND l.timestamp >= ?
                GROUP BY u.id ORDER BY sats DESC
                """,
                (since_ts,),
            ).fetchall()
            return [(r["name"], r["drinks"], r["sats"]) for r in rows]


def _load_meta(raw: str | None) -> dict:
    """Parse a meta column; anything that isn't a JSON object reads as empty."""
    try:
        meta = json.loads(raw) if raw else {}
    except (ValueError, TypeError, RecursionError):
        return {}
    return meta if isinstance(meta, dict) else {}


def _to_entry(row: sqlite3.Row) -> LedgerEntry:
    return LedgerEntry(
        id=row["id"],
        user_id=row["user_id"],
        kind=row["kind"],
        drink_id=row["drink_id"],
        amount_sats=row["amount_sats"],
        amount_usd=row["amount_usd"],
        balance_after_sats=row["balance_after_sats"],
        timestamp=row["timestamp"],
        meta=_load_meta(row["meta"]),
        payment_hash=row["payment_hash"],
    )
