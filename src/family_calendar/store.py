"""Calendar + picture stores: SQLite by default, Postgres optional.

Ported from the LMAO repo's ``lma_core/calendar_pg.py`` / ``calendar_pics.py``
with the same semantics and table shapes, on two backends:

- **SQLite** (default, ``sqlite:///path.db``) — zero setup, one file; the
  schema/triggers are translated (JSONB -> TEXT JSON, ``~`` regex -> a
  registered ``REGEXP`` function, the delete-to-tombstone trigger via
  ``RAISE(IGNORE)``, bookkeeping stamped by the store itself).
- **Postgres** (``postgresql://…``) — the original DDL including the
  ``lmao_cal_touch`` / ``lmao_cal_tombstone`` triggers, so raw ``psql`` edits
  stay syncable there too.

Wire-relevant semantics preserved on BOTH backends:

- ``updated_ms`` is stamped from the DB clock on every insert/update and
  ``rev`` increments, so delta syncs (``sync(since_ms=...)``) re-deliver
  changed rows and a ``since_ms`` watermark sampled from the same DB clock
  never skips a row.
- A hard ``DELETE`` becomes a tombstone row (``deleted = TRUE``), so removals
  propagate to every client; operator hand-written rows (uids that do not
  match Google's id shape) are never retracted by the sync.
- Pictures are 1-bit PNG bytes (+ the 2592-byte row-major ``tile_1bpp`` the
  RoboDog panel renders) keyed by the event's ``pic`` string; storing a
  picture re-stamps the events that use it so displays re-fetch.

Both stores are thread-safe (one connection + a lock), no ORM.

Both backends also **self-heal their connection**. A long-lived store keeps ONE
connection for the life of the process; when that connection dies (a Postgres
backend restart / overlay blip, or an SQLite file handle that can no longer be
used) every later query raised and the failure was sticky — the calendar and
picture reads stayed broken until the process was restarted, which on the panel
looks like "the calendar stopped updating and the pictures vanished". Each
store now reconnects once and retries the statement batch on a
connection-level error (see ``_run`` in ``_SQLiteMixin`` / ``_PgMixin``).
Retrying is safe because every statement issued here is idempotent: ensure
schema DDL, ``INSERT ... ON CONFLICT`` upserts, tombstone UPDATEs and plain
SELECTs.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
import threading
import time
from typing import Any
from urllib.parse import urlparse

_logger = logging.getLogger(__name__)

try:  # psycopg 3 — only needed for the postgres backend
    import psycopg
except ImportError:  # pragma: no cover
    psycopg = None

# Connection-level failures that warrant ONE reconnect + retry.  Resolved at
# call time (not import time) so a swapped-in psycopg — tests, or an
# environment where psycopg is absent — is honoured; an empty tuple matches
# nothing, which keeps the except clause valid without psycopg.
def _pg_operational_errors() -> tuple:
    exc = getattr(psycopg, "OperationalError", None) if psycopg is not None else None
    return (exc,) if isinstance(exc, type) else ()

# SQLite has no socket to lose, but a closed / unusable file handle or an
# interrupted WAL write surfaces as these; reopening the file is the recovery.
_SQLITE_CONN_ERRORS: tuple = (sqlite3.OperationalError, sqlite3.ProgrammingError)

# Hard ceiling on a Postgres reconnect.  Without one, an unreachable server
# blocks the caller on the socket for the OS TCP timeout — and these stores are
# called synchronously from the TCP :4247 service and the gRPC handler.
PG_CONNECT_TIMEOUT_S = 5

DEFAULT_MAX_EVENTS = 100

# Google Calendar event ids: base32hex (``0-9a-v``) masters of 20-64 chars,
# and recurring instances = master + ``_YYYYMMDDTHHMMSSZ``.  "Sync-owned" is
# decided by this uid SHAPE, so the sync never retracts an operator's
# hand-written row.
GCAL_UID_PATTERN = r"^[a-v0-9]{20,64}(_[0-9]{8}T[0-9]{6}Z)?$"

# 176x176 row-major, MSB-first, 1 = ink — the RoboDog headline tile.
TILE_W = 176
TILE_H = 176
TILE_1BPP_SIZE = (TILE_W * TILE_H + 7) // 8  # 3872


def is_gcal_uid(uid: str) -> bool:
    return re.match(GCAL_UID_PATTERN, uid) is not None


def pic_key_for_uid(uid: str) -> str:
    """Stable per-event picture key: ``ev_<sha1(uid)[:12]>``."""
    return "ev_" + hashlib.sha1(uid.encode()).hexdigest()[:12]


def _now_ms() -> int:
    return int(time.time() * 1000)


def _png_bytes_to_tile_1bpp(png_bytes: bytes, tw: int = TILE_W, th: int = TILE_H) -> bytes | None:
    """Downscale a 1-bit PNG to the panel tile; None when Pillow is absent."""
    try:
        import io

        from PIL import Image
    except ImportError:
        return None
    img = Image.open(io.BytesIO(png_bytes)).convert("L")
    assert img is not None
    img = img.resize((tw, th), Image.Resampling.NEAREST)
    px = img.load()
    assert px is not None
    out = bytearray(TILE_1BPP_SIZE)
    for yy in range(th):
        for xx in range(tw):
            if px[xx, yy] < 128:  # black -> ink (bit 1)
                out[(yy * tw + xx) // 8] |= 0x80 >> (xx % 8)
    return bytes(out)


# ---------------------------------------------------------------------------
# Shared SQL (dialect-neutral parts)
# ---------------------------------------------------------------------------

_EVENT_COLS = "uid, calendar_id, title, notes, start_ms, end_ms, deleted, pic, participants"


def _row_to_event(row: tuple) -> dict[str, Any]:
    uid, calendar_id, title, notes, start_ms, end_ms, deleted, pic, participants = row
    return {
        "uid": uid,
        "calendar_id": calendar_id,
        "title": title,
        "notes": notes,
        "start_ms": start_ms,
        "end_ms": end_ms,
        "deleted": bool(deleted),
        "pic": pic or "",
        "participants": participants or [],
    }


def _decode_participants(value: Any) -> list[str]:
    if isinstance(value, (list, tuple)):
        return [str(v) for v in value]
    if not value:
        return []
    try:
        v = json.loads(value)
        return [str(x) for x in v] if isinstance(v, list) else []
    except (TypeError, ValueError):
        return []


# ---------------------------------------------------------------------------
# SQLite backend
# ---------------------------------------------------------------------------

_SQLITE_SCHEMA = """
CREATE TABLE IF NOT EXISTS cal_events (
    uid          TEXT PRIMARY KEY,
    calendar_id  TEXT NOT NULL DEFAULT 'family',
    title        TEXT NOT NULL,
    notes        TEXT NOT NULL DEFAULT '',
    start_ms     INTEGER NOT NULL,
    end_ms       INTEGER NOT NULL,
    created_ms   INTEGER NOT NULL,
    updated_ms   INTEGER NOT NULL,
    rev          INTEGER NOT NULL DEFAULT 1,
    deleted      INTEGER NOT NULL DEFAULT 0,
    pic          TEXT NOT NULL DEFAULT '',
    participants TEXT NOT NULL DEFAULT '[]',
    CHECK (end_ms >= start_ms)
);
CREATE INDEX IF NOT EXISTS cal_events_cal_updated
    ON cal_events (calendar_id, updated_ms);
CREATE TABLE IF NOT EXISTS cal_pics (
    pic_key    TEXT PRIMARY KEY,
    width      INTEGER NOT NULL,
    height     INTEGER NOT NULL,
    mime       TEXT NOT NULL DEFAULT 'image/png',
    bytes      BLOB NOT NULL,
    tile_1bpp  BLOB,
    created_ms INTEGER NOT NULL,
    updated_ms INTEGER NOT NULL
);
-- A hard DELETE becomes a tombstone (deleted=1) and the delete is cancelled:
-- removals propagate as deltas, exactly like the Postgres trigger.
CREATE TRIGGER IF NOT EXISTS cal_tombstone_trg
BEFORE DELETE ON cal_events
FOR EACH ROW
BEGIN
    UPDATE cal_events SET deleted = 1
      WHERE uid = OLD.uid AND calendar_id = OLD.calendar_id;
    SELECT RAISE(IGNORE);
END;
"""

_SQLITE_UPSERT = """
INSERT INTO cal_events(
    uid, calendar_id, title, notes, start_ms, end_ms, pic,
    participants, created_ms, updated_ms, rev
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
ON CONFLICT(uid) DO UPDATE SET
    calendar_id  = excluded.calendar_id,
    title        = excluded.title,
    notes        = excluded.notes,
    start_ms     = excluded.start_ms,
    end_ms       = excluded.end_ms,
    pic          = excluded.pic,
    participants = excluded.participants,
    updated_ms   = MAX(excluded.updated_ms, cal_events.updated_ms + 1),
    rev          = cal_events.rev + 1
"""

_SQLITE_PIC_PUT = """
INSERT INTO cal_pics(
    pic_key, width, height, mime, bytes, tile_1bpp, created_ms, updated_ms
) VALUES (?, ?, ?, 'image/png', ?, ?, ?, ?)
ON CONFLICT(pic_key) DO UPDATE SET
    width = excluded.width,
    height = excluded.height,
    mime = excluded.mime,
    bytes = excluded.bytes,
    tile_1bpp = excluded.tile_1bpp,
    updated_ms = excluded.updated_ms
"""


class _SQLiteMixin:
    """Shared plumbing for the two SQLite stores."""

    _conn: sqlite3.Connection
    _path: str

    def _connect(self, path: str) -> None:
        self._path = path
        conn = sqlite3.connect(path, check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(_SQLITE_SCHEMA)
        conn.commit()
        conn.create_function("regexp", 2, _sqlite_regexp)
        self._conn = conn

    def _reconnect(self) -> None:
        """Replace a connection that can no longer be used (re-opens the file)."""
        conn = self._conn
        try:
            conn.close()
        except Exception:  # noqa: BLE001 — a dead handle must not mask the real error
            pass
        self._connect(self._path)

    def _run(self, fn):
        """Run ``fn(conn)`` under the lock, reopening the DB once on failure.

        A long-lived SQLite connection can be left unusable (a closed handle,
        an interrupted WAL write); without this every later read fails for the
        life of the process.  Retrying re-executes the batch on a fresh
        connection, which is safe: the statements are upserts, idempotent
        UPDATEs and SELECTs.
        """
        with self._lock:
            for attempt in (0, 1):
                try:
                    return fn(self._conn)
                except _SQLITE_CONN_ERRORS as e:
                    if attempt:
                        raise
                    _logger.warning(
                        "SQLite connection unusable (%s) — reopening and retrying", e)
                    self._reconnect()
        raise AssertionError("unreachable")  # pragma: no cover

    def _db_now_ms(self) -> int:
        cur = self._conn.execute(
            "SELECT CAST((julianday('now') - 2440587.5) * 86400000 AS INTEGER)"
        )
        return int(cur.fetchone()[0])


def _sqlite_regexp(pattern: str, value: str | None) -> int:
    if value is None:
        return 0
    return 1 if re.match(pattern, value) else 0


class SQLiteCalendarStore(_SQLiteMixin):
    def __init__(self, path: str) -> None:
        self._lock = threading.Lock()
        self._connect(path)

    def sync(self, calendar_id: str, since_ms: int = 0, max_events: int = 0,
             participant: str = "") -> tuple[list[dict[str, Any]], int]:
        if max_events <= 0:
            max_events = DEFAULT_MAX_EVENTS
        where = "WHERE calendar_id = ? AND updated_ms > ?"
        params: list[Any] = [calendar_id, int(since_ms)]
        if participant:
            where += (" AND EXISTS (SELECT 1 FROM json_each(cal_events.participants) je"
                      " WHERE je.value = ?)")
            params.append(participant)
        params.append(max_events + 1)

        def _read(conn: sqlite3.Connection) -> tuple[int, list[tuple]]:
            cur = conn.execute(
                "SELECT CAST((julianday('now') - 2440587.5) * 86400000 AS INTEGER)")
            sampled = int(cur.fetchone()[0])
            cur = conn.execute(
                f"""SELECT {_EVENT_COLS} FROM cal_events {where}
                    ORDER BY updated_ms LIMIT ?""",
                tuple(params),
            )
            return sampled, cur.fetchall()

        watermark, rows = self._run(_read)
        # SQLite stamps milliseconds; a row CHANGED in the same millisecond the
        # watermark was sampled would carry updated_ms == watermark and a
        # strict `>` would silently drop it forever.  Handing the client
        # watermark-1 re-delivers that same-ms row (a harmless duplicate —
        # clients upsert by uid), matching the documented worst case.
        watermark = max(0, watermark - 1)
        if len(rows) > max_events:
            _logger.warning(
                "Calendar sync window exceeds %d events (truncated) — "
                "client should re-sync with a larger max_events", max_events)
            rows = rows[:max_events]
        return [_row_to_event((r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[7],
                               _decode_participants(r[8]))) for r in rows], watermark

    def upsert(self, calendar_id: str, uid: str, title: str, notes: str,
               start_ms: int, end_ms: int, pic: str,
               participants: list[str]) -> None:
        def _write(conn: sqlite3.Connection) -> None:
            now = self._db_now_ms()
            conn.execute(
                _SQLITE_UPSERT,
                (uid, calendar_id, title, notes, int(start_ms), int(end_ms),
                 pic, json.dumps(sorted(participants)), now, now),
            )
            conn.commit()

        self._run(_write)

    def tombstone(self, calendar_id: str, uid: str) -> None:
        def _write(conn: sqlite3.Connection) -> None:
            conn.execute(
                "UPDATE cal_events SET deleted = 1 WHERE uid = ? AND calendar_id = ?",
                (uid, calendar_id),
            )
            conn.commit()

        self._run(_write)

    def gcal_rows_in_window(self, calendar_id: str, from_ms: int,
                            to_ms: int) -> list[dict[str, Any]]:
        def _read(conn: sqlite3.Connection) -> list[tuple]:
            cur = conn.execute(
                """SELECT uid, title, start_ms, end_ms FROM cal_events
                   WHERE calendar_id = ? AND deleted = 0
                     AND start_ms >= ? AND start_ms < ?
                     AND uid REGEXP ?
                   ORDER BY start_ms""",
                (calendar_id, int(from_ms), int(to_ms), GCAL_UID_PATTERN),
            )
            return cur.fetchall()

        rows = self._run(_read)
        return [{"uid": r[0], "title": r[1], "start_ms": r[2], "end_ms": r[3]}
                for r in rows]

    def tombstone_missing(self, calendar_id: str, keep_uids: list[str],
                          from_ms: int, to_ms: int) -> list[str]:
        def _write(conn: sqlite3.Connection) -> list[str]:
            holders = ",".join("?" * len(keep_uids)) or "''"
            cur = conn.execute(
                f"""SELECT uid FROM cal_events
                   WHERE calendar_id = ? AND deleted = 0
                     AND start_ms >= ? AND start_ms < ?
                     AND uid REGEXP ?
                     AND uid NOT IN ({holders})
                """,
                (calendar_id, int(from_ms), int(to_ms), GCAL_UID_PATTERN,
                 *keep_uids),
            )
            doomed = [r[0] for r in cur.fetchall()]
            for uid in doomed:
                conn.execute(
                    "UPDATE cal_events SET deleted = 1 WHERE uid = ?", (uid,))
            conn.commit()
            return doomed

        return self._run(_write)

    def events_for_pics(self, cutoff_ms: int, now_ms: int) -> list[tuple]:
        """(uid, title, pic, participants) of live kid events, nearest-now first."""
        def _read(conn: sqlite3.Connection) -> list[tuple]:
            cur = conn.execute(
                """SELECT uid, title, pic, participants FROM cal_events
                   WHERE deleted = 0 AND participants <> '[]' AND pic <> ''
                     AND start_ms > ?
                   ORDER BY abs(start_ms - ?), start_ms""",
                (int(cutoff_ms), int(now_ms)),
            )
            return cur.fetchall()

        rows = self._run(_read)
        return [(r[0], r[1], r[2], _decode_participants(r[3])) for r in rows]

    def close(self) -> None:
        with self._lock:
            self._conn.close()


class SQLitePicStore(_SQLiteMixin):
    def __init__(self, path: str) -> None:
        self._lock = threading.Lock()
        self._connect(path)

    def put(self, pic_key: str, png_bytes: bytes, width: int, height: int) -> dict[str, Any]:
        tile = _png_bytes_to_tile_1bpp(png_bytes)

        def _write(conn: sqlite3.Connection) -> tuple:
            now = self._db_now_ms()
            conn.execute(
                _SQLITE_PIC_PUT,
                (pic_key, int(width), int(height), png_bytes, tile, now, now),
            )
            # Re-stamp every live event using this pic so displays re-fetch it
            # (the Postgres backend gets the same effect via the touch trigger).
            # MAX() guarantees the stamp strictly ADVANCES the row's clock even
            # when the DB millisecond has not ticked since the last watermark,
            # so a delta since_ms never misses the change.
            conn.execute(
                """UPDATE cal_events SET title = title, rev = rev + 1,
                       updated_ms = MAX(?, updated_ms + 1)
                   WHERE pic = ? AND deleted = 0""",
                (now, pic_key),
            )
            conn.commit()
            cur = conn.execute(
                "SELECT pic_key, width, height, mime, bytes, tile_1bpp,"
                " created_ms, updated_ms FROM cal_pics WHERE pic_key = ?",
                (pic_key,),
            )
            return cur.fetchone()

        return self._row_to_pic(self._run(_write))

    @staticmethod
    def _row_to_pic(row: tuple) -> dict[str, Any]:
        return {
            "pic_key": row[0], "width": row[1], "height": row[2], "mime": row[3],
            "bytes": bytes(row[4]),
            "tile_1bpp": bytes(row[5]) if row[5] is not None else None,
            "created_ms": row[6], "updated_ms": row[7],
        }

    def get(self, pic_key: str) -> dict[str, Any] | None:
        def _read(conn: sqlite3.Connection) -> tuple | None:
            cur = conn.execute(
                "SELECT pic_key, width, height, mime, bytes, tile_1bpp,"
                " created_ms, updated_ms FROM cal_pics WHERE pic_key = ?",
                (pic_key,),
            )
            return cur.fetchone()

        row = self._run(_read)
        return self._row_to_pic(row) if row else None

    def keys(self) -> list[str]:
        def _read(conn: sqlite3.Connection) -> list[tuple]:
            cur = conn.execute("SELECT pic_key FROM cal_pics ORDER BY pic_key")
            return cur.fetchall()

        return [r[0] for r in self._run(_read)]

    def art_hashes(self) -> dict[str, str]:
        def _read(conn: sqlite3.Connection) -> list[tuple]:
            cur = conn.execute("SELECT pic_key, bytes FROM cal_pics")
            return cur.fetchall()

        return {hashlib.md5(bytes(b)).hexdigest(): k
                for k, b in self._run(_read)}

    def close(self) -> None:
        with self._lock:
            self._conn.close()


# ---------------------------------------------------------------------------
# Postgres backend (the original LMAO DDL, self-contained)
# ---------------------------------------------------------------------------

_PG_SCHEMA = """
CREATE TABLE IF NOT EXISTS cal_events (
    uid         TEXT PRIMARY KEY,
    calendar_id TEXT NOT NULL DEFAULT 'family',
    title       TEXT NOT NULL,
    notes       TEXT NOT NULL DEFAULT '',
    start_ms    BIGINT NOT NULL,
    end_ms      BIGINT NOT NULL,
    created_ms  BIGINT NOT NULL,
    updated_ms  BIGINT NOT NULL,
    rev         INTEGER NOT NULL DEFAULT 1,
    deleted     BOOLEAN NOT NULL DEFAULT FALSE,
    pic         TEXT NOT NULL DEFAULT '',
    participants JSONB NOT NULL DEFAULT '[]',
    CHECK (end_ms >= start_ms)
);
CREATE INDEX IF NOT EXISTS cal_events_cal_updated
    ON cal_events (calendar_id, updated_ms);
ALTER TABLE cal_events
    ADD COLUMN IF NOT EXISTS participants JSONB NOT NULL DEFAULT '[]';
CREATE TABLE IF NOT EXISTS cal_pics (
    pic_key    TEXT PRIMARY KEY,
    width      SMALLINT NOT NULL,
    height     SMALLINT NOT NULL,
    mime       TEXT NOT NULL DEFAULT 'image/png',
    bytes      BYTEA NOT NULL,
    tile_1bpp  BYTEA,
    created_ms BIGINT NOT NULL,
    updated_ms BIGINT NOT NULL
)
"""

_PG_TOUCH_FN = """
CREATE OR REPLACE FUNCTION lmao_cal_touch() RETURNS trigger AS $$
BEGIN
    NEW.updated_ms := (EXTRACT(epoch FROM clock_timestamp()) * 1000)::bigint;
    NEW.rev := CASE WHEN TG_OP = 'INSERT' THEN 1 ELSE OLD.rev + 1 END;
    RETURN NEW;
END $$ LANGUAGE plpgsql;
"""

_PG_TOMBSTONE_FN = """
CREATE OR REPLACE FUNCTION lmao_cal_tombstone() RETURNS trigger AS $$
BEGIN
    UPDATE cal_events SET deleted = TRUE WHERE uid = OLD.uid AND calendar_id = OLD.calendar_id;
    RETURN NULL;  -- cancel the hard delete; the row now is a tombstone
END $$ LANGUAGE plpgsql;
"""

_PG_TRIGGERS = """
DROP TRIGGER IF EXISTS lmao_cal_touch_trg ON cal_events;
CREATE TRIGGER lmao_cal_touch_trg
    BEFORE INSERT OR UPDATE ON cal_events
    FOR EACH ROW EXECUTE FUNCTION lmao_cal_touch();
DROP TRIGGER IF EXISTS lmao_cal_tombstone_trg ON cal_events;
CREATE TRIGGER lmao_cal_tombstone_trg
    BEFORE DELETE ON cal_events
    FOR EACH ROW EXECUTE FUNCTION lmao_cal_tombstone();
"""

# Everything a fresh connection must (re-)apply: tables + the bookkeeping and
# tombstone triggers.  Idempotent, so it is safe to re-run on every reconnect.
_PG_SETUP = (_PG_SCHEMA, _PG_TOUCH_FN, _PG_TOMBSTONE_FN, _PG_TRIGGERS)

_PG_UPSERT = """
INSERT INTO cal_events(
    uid, calendar_id, title, notes, start_ms, end_ms, pic, participants, created_ms
) VALUES (
    %s, %s, %s, %s, %s, %s, %s, %s::jsonb,
    (EXTRACT(epoch FROM clock_timestamp()) * 1000)::bigint
)
ON CONFLICT (uid) DO UPDATE SET
    calendar_id = EXCLUDED.calendar_id,
    title       = EXCLUDED.title,
    notes       = EXCLUDED.notes,
    start_ms    = EXCLUDED.start_ms,
    end_ms      = EXCLUDED.end_ms,
    pic         = EXCLUDED.pic,
    participants = EXCLUDED.participants
"""

_PG_PIC_PUT = """
INSERT INTO cal_pics(
    pic_key, width, height, mime, bytes, tile_1bpp, created_ms, updated_ms
) VALUES (%s, %s, %s, 'image/png', %s, %s, %s, %s)
ON CONFLICT(pic_key) DO UPDATE SET
    width = excluded.width,
    height = excluded.height,
    mime = excluded.mime,
    bytes = excluded.bytes,
    tile_1bpp = excluded.tile_1bpp,
    updated_ms = excluded.updated_ms
"""


class _PgMixin:
    """Shared plumbing for the two Postgres stores: one connection, self-healing.

    The connection lives as long as the process.  When the server side goes
    away (a backend restart, a rescheduled Postgres pod, an overlay blip) the
    socket dies and psycopg keeps raising ``OperationalError`` on every later
    query — sticky, so calendar *and* picture reads stay broken until the
    process restarts.  ``_run`` discards the dead connection, reconnects (with
    a short connect timeout) and retries the statement batch once.
    """

    _conn: Any
    _dsn: str

    def _connect(self) -> None:
        assert psycopg is not None  # guarded by each store's __init__
        conn = psycopg.connect(
            self._dsn, autocommit=True, connect_timeout=PG_CONNECT_TIMEOUT_S
        )
        try:
            for sql in _PG_SETUP:
                with conn.cursor() as cur:
                    cur.execute(sql)
        except Exception:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
            raise
        self._conn = conn

    def _reconnect(self) -> None:
        """Replace a dead connection (the ensure-schema DDL is re-applied)."""
        conn = self._conn
        try:
            conn.close()
        except Exception:  # noqa: BLE001 — a dead socket must not mask the error
            pass
        self._connect()

    @staticmethod
    def _is_dead(conn: Any) -> bool:
        # `is True`, not truthiness: a fake connection in tests may not carry
        # psycopg's closed/broken attributes at all.
        return (getattr(conn, "closed", False) is True
                or getattr(conn, "broken", False) is True)

    def _run(self, fn):
        """Run ``fn(cursor)`` under the lock, reconnecting once on failure."""
        with self._lock:
            for attempt in (0, 1):
                if self._is_dead(self._conn):
                    self._connect()
                try:
                    with self._conn.cursor() as cur:
                        return fn(cur)
                except _pg_operational_errors() as e:
                    if attempt:
                        raise
                    _logger.warning(
                        "Postgres connection lost (%s) — reconnecting and retrying",
                        e)
                    self._reconnect()
        raise AssertionError("unreachable")  # pragma: no cover


class PostgresCalendarStore(_PgMixin):
    def __init__(self, dsn: str) -> None:
        if psycopg is None:
            raise ImportError(
                "psycopg is not installed. Install with: pip install 'psycopg[binary]'"
            )
        self._lock = threading.Lock()
        self._dsn = dsn
        self._connect()

    def sync(self, calendar_id: str, since_ms: int = 0, max_events: int = 0,
             participant: str = "") -> tuple[list[dict[str, Any]], int]:
        if max_events <= 0:
            max_events = DEFAULT_MAX_EVENTS
        where = "WHERE calendar_id = %s AND updated_ms > %s"
        params: list[Any] = [calendar_id, int(since_ms)]
        if participant:
            where += " AND participants @> %s::jsonb"
            params.append(json.dumps(participant))
        params.append(max_events + 1)

        def _read(cur: Any) -> tuple[int, list[tuple]]:
            cur.execute(
                "SELECT (EXTRACT(epoch FROM clock_timestamp()) * 1000)::bigint")
            sampled = int(cur.fetchone()[0])
            cur.execute(
                f"""SELECT {_EVENT_COLS} FROM cal_events {where}
                    ORDER BY updated_ms LIMIT %s""",
                tuple(params),
            )
            return sampled, cur.fetchall()

        watermark, rows = self._run(_read)
        if len(rows) > max_events:
            _logger.warning(
                "Calendar sync window exceeds %d events (truncated)", max_events)
            rows = rows[:max_events]
        return [_row_to_event(r) for r in rows], watermark

    def upsert(self, calendar_id: str, uid: str, title: str, notes: str,
               start_ms: int, end_ms: int, pic: str,
               participants: list[str]) -> None:
        def _write(cur: Any) -> None:
            cur.execute(
                _PG_UPSERT,
                (uid, calendar_id, title, notes, int(start_ms), int(end_ms),
                 pic, json.dumps(sorted(participants))),
            )

        self._run(_write)

    def tombstone(self, calendar_id: str, uid: str) -> None:
        def _write(cur: Any) -> None:
            cur.execute(
                "UPDATE cal_events SET deleted = TRUE"
                " WHERE uid = %s AND calendar_id = %s",
                (uid, calendar_id),
            )

        self._run(_write)

    def gcal_rows_in_window(self, calendar_id: str, from_ms: int,
                            to_ms: int) -> list[dict[str, Any]]:
        def _read(cur: Any) -> list[tuple]:
            cur.execute(
                """SELECT uid, title, start_ms, end_ms FROM cal_events
                   WHERE calendar_id = %s AND deleted = FALSE
                     AND start_ms >= %s AND start_ms < %s
                     AND uid ~ %s
                   ORDER BY start_ms""",
                (calendar_id, int(from_ms), int(to_ms), GCAL_UID_PATTERN),
            )
            return cur.fetchall()

        rows = self._run(_read)
        return [{"uid": r[0], "title": r[1], "start_ms": r[2], "end_ms": r[3]}
                for r in rows]

    def tombstone_missing(self, calendar_id: str, keep_uids: list[str],
                          from_ms: int, to_ms: int) -> list[str]:
        def _write(cur: Any) -> list[tuple]:
            cur.execute(
                """UPDATE cal_events SET deleted = TRUE
                   WHERE calendar_id = %s AND deleted = FALSE
                     AND start_ms >= %s AND start_ms < %s
                     AND uid ~ %s
                     AND NOT (uid = ANY(%s))
                   RETURNING uid""",
                (calendar_id, int(from_ms), int(to_ms), GCAL_UID_PATTERN,
                 list(keep_uids)),
            )
            return cur.fetchall()

        return [r[0] for r in self._run(_write)]

    def events_for_pics(self, cutoff_ms: int, now_ms: int) -> list[tuple]:
        def _read(cur: Any) -> list[tuple]:
            cur.execute(
                """SELECT uid, title, pic, participants FROM cal_events
                   WHERE deleted = FALSE AND participants <> '[]'::jsonb AND pic <> ''
                     AND start_ms > %s
                   ORDER BY abs(start_ms - %s), start_ms""",
                (int(cutoff_ms), int(now_ms)),
            )
            return cur.fetchall()

        rows = self._run(_read)
        return [(r[0], r[1], r[2], list(r[3] or [])) for r in rows]

    def close(self) -> None:
        with self._lock:
            self._conn.close()


class PostgresPicStore(_PgMixin):
    DEFAULT_MIME = "image/png"

    def __init__(self, dsn: str) -> None:
        if psycopg is None:
            raise ImportError(
                "psycopg is not installed. Install with: pip install 'psycopg[binary]'"
            )
        self._lock = threading.Lock()
        self._dsn = dsn
        self._connect()

    def put(self, pic_key: str, png_bytes: bytes, width: int, height: int) -> dict[str, Any]:
        tile = _png_bytes_to_tile_1bpp(png_bytes)
        now_ms = _now_ms()

        def _write(cur: Any) -> tuple | None:
            cur.execute(
                _PG_PIC_PUT,
                (pic_key, int(width), int(height), png_bytes, tile, now_ms, now_ms),
            )
            # Bump updated_ms/rev on every live event using this pic (the touch
            # trigger fires even for this no-op-value UPDATE) so displays
            # re-deliver the tile.
            cur.execute(
                "UPDATE cal_events SET title = title WHERE pic = %s AND deleted = FALSE",
                (pic_key,),
            )
            cur.execute(
                "SELECT pic_key, width, height, mime, bytes, tile_1bpp,"
                " created_ms, updated_ms FROM cal_pics WHERE pic_key = %s",
                (pic_key,),
            )
            return cur.fetchone()

        row = self._run(_write)
        if row is None:  # an INSERT ... ON CONFLICT DO UPDATE always returns
            raise RuntimeError(f"pic put did not return a row for {pic_key!r}")
        return self._row_to_pic(row)

    @staticmethod
    def _row_to_pic(row: tuple) -> dict[str, Any]:
        return {
            "pic_key": row[0], "width": row[1], "height": row[2], "mime": row[3],
            "bytes": bytes(row[4]),
            "tile_1bpp": bytes(row[5]) if row[5] is not None else None,
            "created_ms": row[6], "updated_ms": row[7],
        }

    def get(self, pic_key: str) -> dict[str, Any] | None:
        def _read(cur: Any) -> tuple | None:
            cur.execute(
                "SELECT pic_key, width, height, mime, bytes, tile_1bpp,"
                " created_ms, updated_ms FROM cal_pics WHERE pic_key = %s",
                (pic_key,),
            )
            return cur.fetchone()

        row = self._run(_read)
        return self._row_to_pic(row) if row else None

    def keys(self) -> list[str]:
        def _read(cur: Any) -> list[tuple]:
            cur.execute("SELECT pic_key FROM cal_pics ORDER BY pic_key")
            return cur.fetchall()

        return [r[0] for r in self._run(_read)]

    def art_hashes(self) -> dict[str, str]:
        def _read(cur: Any) -> list[tuple]:
            cur.execute("SELECT pic_key, md5(bytes) FROM cal_pics")
            return cur.fetchall()

        return {h: k for k, h in self._run(_read)}

    def close(self) -> None:
        with self._lock:
            self._conn.close()


# ---------------------------------------------------------------------------
# Factory
# ---------------------------------------------------------------------------

def sqlite_path_from_url(url: str) -> str:
    """``sqlite:///family_calendar.db`` -> ``family_calendar.db`` (absolute ok)."""
    rest = url[len("sqlite:///"):]
    return rest if rest.startswith("/") else rest


def open_calendar_store(url: str):
    if url.startswith("sqlite:///"):
        return SQLiteCalendarStore(sqlite_path_from_url(url))
    if urlparse(url).scheme.startswith("postgres"):
        return PostgresCalendarStore(url)
    raise ValueError(f"unsupported database url: {url!r}")


def open_pic_store(url: str):
    if url.startswith("sqlite:///"):
        return SQLitePicStore(sqlite_path_from_url(url))
    if urlparse(url).scheme.startswith("postgres"):
        return PostgresPicStore(url)
    raise ValueError(f"unsupported database url: {url!r}")


def open_stores(url: str) -> tuple[Any, Any]:
    """Both stores on the same database URL."""
    return open_calendar_store(url), open_pic_store(url)
