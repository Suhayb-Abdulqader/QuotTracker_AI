"""SQLite persistence layer for QuotTracker."""

import json
import os
import sqlite3
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv


BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")
DB_SETTING = os.getenv("DB_URL", "").strip()
DEFAULT_OWNER = os.getenv("ADMIN_USERNAME", "admin")
if DB_SETTING == ":memory:":
    DB_FILE = DB_SETTING
else:
    db_path = Path(DB_SETTING) if DB_SETTING else Path("quottracker.db")
    DB_FILE = str((db_path if db_path.is_absolute() else BASE_DIR / db_path).resolve())


def init_db():
    """Create tables if they don't exist. Safe to call many times."""
    conn = get_db()
    if DB_FILE != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA foreign_keys = OFF")
    existing_tables = {
        row["name"] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    migrate_legacy = (
        "requests" in existing_tables
        and "owner" not in {
            row["name"] for row in conn.execute("PRAGMA table_info(requests)")
        }
    )
    if migrate_legacy:
        for table in ("requests", "tracker", "quote_items", "audit_log"):
            if table in existing_tables:
                conn.execute(
                    f"CREATE TEMP TABLE legacy_{table} AS SELECT * FROM {table}"
                )
        for table in ("quote_items", "tracker", "requests", "audit_log"):
            if table in existing_tables:
                conn.execute(f"DROP TABLE {table}")

    conn.execute("""CREATE TABLE IF NOT EXISTS requests (
        owner             TEXT NOT NULL,
        request_no        TEXT NOT NULL,
        door_name         TEXT,
        quotation_no      TEXT,
        vendor_po         TEXT,
        brand             TEXT,
        request_date      TEXT,
        installation_date TEXT,
        source            TEXT,
        created_at        TEXT,
        updated_at        TEXT,
        PRIMARY KEY(owner, request_no))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS tracker (
        owner             TEXT NOT NULL,
        request_no        TEXT NOT NULL,
        door_name         TEXT,
        quotation_no      TEXT,
        vendor_po         TEXT,
        brand             TEXT,
        request_date      TEXT,
        installation_date TEXT,
        amount            REAL,
        status            TEXT,
        category          TEXT,
        sharepoint_folder TEXT,
        synced_at         TEXT,
        created_at        TEXT,
        updated_at        TEXT,
        PRIMARY KEY(owner, request_no))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS quote_items (
        id            INTEGER PRIMARY KEY AUTOINCREMENT,
        owner         TEXT NOT NULL,
        request_no    TEXT NOT NULL,
        element       TEXT,
        category      TEXT,
        brand         TEXT,
        amount_sar    REAL,
        amount_usd    REAL,
        created_at    TEXT NOT NULL,
        FOREIGN KEY(owner, request_no)
            REFERENCES tracker(owner, request_no) ON DELETE CASCADE)""")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_quote_items_owner_request "
        "ON quote_items(owner, request_no, id)"
    )
    conn.execute("""CREATE TABLE IF NOT EXISTS audit_log (
        id            INTEGER PRIMARY KEY AUTOINCREMENT,
        owner         TEXT NOT NULL,
        request_no    TEXT,
        action        TEXT,
        table_name    TEXT,
        old_values    TEXT,
        new_values    TEXT,
        source        TEXT,
        confirmed_by  TEXT,
        created_at    TEXT)""")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_audit_log_created_at "
        "ON audit_log(created_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_audit_log_owner_request_created "
        "ON audit_log(owner, request_no, created_at)"
    )
    if migrate_legacy:
        conn.execute("""
            INSERT INTO requests
                (owner, request_no, door_name, quotation_no, vendor_po, brand,
                 request_date, installation_date, source, created_at, updated_at)
            SELECT ?, request_no, door_name, quotation_no, vendor_po, brand,
                   request_date, installation_date, source, created_at, updated_at
            FROM legacy_requests
        """, (DEFAULT_OWNER,))
        if "legacy_tracker" in {
            row["name"] for row in conn.execute(
                "SELECT name FROM sqlite_temp_master WHERE type='table'"
            )
        }:
            conn.execute("""
                INSERT INTO tracker
                    (owner, request_no, door_name, quotation_no, vendor_po, brand,
                     request_date, installation_date, amount, status, category,
                     sharepoint_folder, synced_at, created_at, updated_at)
                SELECT ?, request_no, door_name, quotation_no, vendor_po, brand,
                       request_date, installation_date, amount, status, category,
                       sharepoint_folder, synced_at, created_at, updated_at
                FROM legacy_tracker
            """, (DEFAULT_OWNER,))
        if "legacy_quote_items" in {
            row["name"] for row in conn.execute(
                "SELECT name FROM sqlite_temp_master WHERE type='table'"
            )
        }:
            conn.execute("""
                INSERT INTO quote_items
                    (id, owner, request_no, element, category, brand,
                     amount_sar, amount_usd, created_at)
                SELECT id, ?, request_no, element, category, brand,
                       amount_sar, amount_usd, created_at
                FROM legacy_quote_items
            """, (DEFAULT_OWNER,))
        if "legacy_audit_log" in {
            row["name"] for row in conn.execute(
                "SELECT name FROM sqlite_temp_master WHERE type='table'"
            )
        }:
            conn.execute("""
                INSERT INTO audit_log
                    (id, owner, request_no, action, table_name, old_values,
                     new_values, source, confirmed_by, created_at)
                SELECT id, ?, request_no, action, table_name, old_values,
                       new_values, source, confirmed_by, created_at
                FROM legacy_audit_log
            """, (DEFAULT_OWNER,))
        for table in ("requests", "tracker", "quote_items", "audit_log"):
            conn.execute(f"DROP TABLE IF EXISTS legacy_{table}")
    conn.commit()
    conn.execute("PRAGMA foreign_keys = ON")
    conn.close()


def get_db():
    """Return a plain connection. Caller must commit() and close()."""
    conn = sqlite3.connect(DB_FILE, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 10000")
    return conn


def _now():
    return datetime.now().isoformat(timespec="seconds")


# ── requests ──────────────────────────────────────────────────────

def upsert_request(
    conn, row: dict, source: str = "sheet", owner: str = DEFAULT_OWNER
):
    now = _now()
    conn.execute("""
        INSERT INTO requests
            (owner, request_no, door_name, quotation_no, vendor_po, brand,
             request_date, installation_date, source, created_at, updated_at)
        VALUES (?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(owner, request_no) DO UPDATE SET
            door_name=excluded.door_name,
            quotation_no=excluded.quotation_no,
            vendor_po=excluded.vendor_po,
            brand=excluded.brand,
            request_date=excluded.request_date,
            installation_date=excluded.installation_date,
            source=excluded.source,
            updated_at=excluded.updated_at
    """, (owner, row.get("request_no"), row.get("door_name"), row.get("quotation_no"),
          row.get("vendor_po"), row.get("brand"), row.get("request_date"),
          row.get("installation_date"), source, now, now))


def get_all_requests(conn, owner: str = DEFAULT_OWNER) -> list[dict]:
    return [dict(r) for r in
            conn.execute(
                "SELECT * FROM requests WHERE owner=? ORDER BY request_no",
                (owner,),
            ).fetchall()]


# ── tracker ───────────────────────────────────────────────────────

def insert_tracker_row(
    conn, row: dict, source: str = "sync", owner: str = DEFAULT_OWNER
):
    now = _now()
    rno = row.get("Request No") or row.get("request_no")
    cursor = conn.execute("""
        INSERT OR IGNORE INTO tracker
            (owner, request_no, door_name, quotation_no, vendor_po, brand,
             request_date, installation_date, amount, status,
             category, sharepoint_folder, synced_at, created_at, updated_at)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
    """, (owner, rno,
          row.get("Door Name")         or row.get("door_name"),
          row.get("Quotation No")      or row.get("quotation_no"),
          row.get("Vendor PO")         or row.get("vendor_po"),
          row.get("Brand")             or row.get("brand"),
          row.get("Request Date")      or row.get("request_date"),
          row.get("Installation Date") or row.get("installation_date"),
          row.get("Amount") if row.get("Amount") is not None else row.get("amount"),
          row.get("Status")            or row.get("status") or "Pending",
          row.get("Category")          or row.get("category"),
          row.get("SharePoint Folder") or row.get("sharepoint_folder"),
          now, now, now))
    if cursor.rowcount:
        _log(conn, owner, rno, "INSERT", "tracker", None, dict(row), source)
    return cursor.rowcount > 0


def update_tracker_row(
    conn, request_no: str, updates: dict, source: str = "sync",
    owner: str = DEFAULT_OWNER,
):
    if not updates:
        return
    col_map = {
        "Door Name": "door_name", "Quotation No": "quotation_no",
        "Vendor PO": "vendor_po", "Brand": "brand",
        "Request Date": "request_date", "Installation Date": "installation_date",
        "Amount": "amount", "Status": "status",
        "Category": "category",
        "SharePoint Folder": "sharepoint_folder",
    }
    db_updates = {col_map.get(k, k): v for k, v in updates.items()
                  if col_map.get(k, k) in set(col_map.values())}
    if not db_updates:
        return
    previous = get_tracker_row(conn, request_no, owner)
    db_updates["updated_at"] = _now()
    cols = ", ".join(f"{c}=?" for c in db_updates)
    conn.execute(f"UPDATE tracker SET {cols} WHERE owner=? AND request_no=?",
                 [*db_updates.values(), owner, request_no])
    _log(conn, owner, request_no, "UPDATE", "tracker", previous, updates, source)


def get_all_tracker(conn, owner: str = DEFAULT_OWNER) -> list[dict]:
    return [dict(r) for r in
            conn.execute(
                "SELECT * FROM tracker WHERE owner=? ORDER BY updated_at DESC",
                (owner,),
            ).fetchall()]


def get_tracker_row(
    conn, request_no: str, owner: str = DEFAULT_OWNER
) -> dict | None:
    r = conn.execute(
        "SELECT * FROM tracker WHERE owner=? AND request_no=?",
        (owner, request_no),
    ).fetchone()
    return dict(r) if r else None


def insert_quote_items(
    conn, request_no: str, items: list[dict], source: str = "pdf",
    owner: str = DEFAULT_OWNER,
):
    if not items:
        return
    created_at = _now()
    conn.executemany(
        """INSERT INTO quote_items
            (owner, request_no, element, category, brand, amount_sar, amount_usd, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        [
            (
                owner,
                request_no,
                item.get("element"),
                item.get("category"),
                item.get("brand"),
                item.get("amount_sar"),
                item.get("amount_usd"),
                created_at,
            )
            for item in items
        ],
    )
    _log(conn, owner, request_no, "INSERT", "quote_items", None, items, source)


def get_quote_items_by_request(
    conn, owner: str = DEFAULT_OWNER
) -> dict[str, list[dict]]:
    rows = conn.execute(
        "SELECT request_no, element, category, brand, amount_sar, amount_usd "
        "FROM quote_items WHERE owner=? ORDER BY request_no, id",
        (owner,),
    ).fetchall()
    result: dict[str, list[dict]] = {}
    for row in rows:
        result.setdefault(row["request_no"], []).append(dict(row))
    return result


def get_row_count(conn) -> int:
    return conn.execute("SELECT COUNT(*) FROM requests").fetchone()[0]


# ── audit log ─────────────────────────────────────────────────────

def _log(conn, owner, request_no, action, table_name, old, new, source):
    conn.execute("""
        INSERT INTO audit_log
            (owner, request_no, action, table_name, old_values, new_values,
             source, confirmed_by, created_at)
        VALUES (?,?,?,?,?,?,?,?,?)
    """, (owner, request_no, action, table_name,
          json.dumps(old, default=str) if old else None,
          json.dumps(new, default=str) if new else None,
          source, owner, _now()))


def get_audit_log(
    conn, request_no: str = None, limit: int = 100,
    owner: str = DEFAULT_OWNER,
) -> list[dict]:
    if request_no:
        rows = conn.execute(
            "SELECT * FROM audit_log WHERE owner=? AND request_no=? "
            "ORDER BY created_at DESC LIMIT ?",
            (owner, request_no, limit)).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM audit_log WHERE owner=? ORDER BY created_at DESC LIMIT ?",
            (owner, limit)).fetchall()
    return [dict(r) for r in rows]


def count_audit_actions_since(
    conn, since: str, actions: tuple[str, ...], owner: str = DEFAULT_OWNER
) -> int:
    placeholders = ",".join("?" for _ in actions)
    row = conn.execute(
        f"SELECT COUNT(*) FROM audit_log WHERE owner=? AND created_at >= ? "
        f"AND action IN ({placeholders})",
        (owner, since, *actions),
    ).fetchone()
    return int(row[0])


def get_activity_counts(
    conn, day_start: str, day_end: str, owner: str = DEFAULT_OWNER
) -> dict[str, int]:
    rows = conn.execute(
        "SELECT substr(created_at, 1, 10) AS day, COUNT(*) AS count "
        "FROM audit_log WHERE owner=? AND created_at >= ? AND created_at < ? "
        "GROUP BY substr(created_at, 1, 10)",
        (owner, day_start, day_end),
    ).fetchall()
    return {row["day"]: int(row["count"]) for row in rows}


def get_activity_events(
    conn, start: str, end: str, owner: str = DEFAULT_OWNER
) -> list[dict]:
    rows = conn.execute(
        "SELECT request_no, action, table_name, source, created_at, "
        "old_values, new_values "
        "FROM audit_log WHERE owner=? AND created_at >= ? AND created_at < ? "
        "ORDER BY created_at DESC, id DESC",
        (owner, start, end),
    ).fetchall()
    return [dict(row) for row in rows]
