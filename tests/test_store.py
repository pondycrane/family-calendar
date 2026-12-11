"""Store semantics: delta sync, tombstones, participant filter, pics."""

import hashlib
import json
import os
import time

import pytest

from family_calendar import store as store_mod
from family_calendar.store import (
    GCAL_UID_PATTERN,
    SQLiteCalendarStore,
    SQLitePicStore,
    open_stores,
    pic_key_for_uid,
)


def gcal_uid(n: int = 0, instance: str = "") -> str:
    """A uid that matches Google's id shape (so the sync owns it)."""
    base = format(n, "x").rjust(20, "0")[:20]
    return base if not instance else base + instance


def manual_uid() -> str:
    """A uid the sync must never retract (operator-written rows)."""
    return "family-occasion-1"


@pytest.fixture()
def cal(tmp_path):
    s = SQLiteCalendarStore(str(tmp_path / "test.db"))
    yield s
    s.close()


def test_upsert_and_delta_sync(cal):
    cal.upsert("family", gcal_uid(1), "J tennis", "", 1000, 2000, "ev_x", ["alex"])
    events, wm = cal.sync("family", since_ms=0)
    assert len(events) == 1
    assert events[0]["title"] == "J tennis"
    assert events[0]["participants"] == ["alex"]
    assert events[0]["deleted"] is False

    # a delta after the watermark returns nothing; a changed row is re-delivered
    _, wm2 = cal.sync("family", since_ms=0)
    time.sleep(0.02)
    events, _ = cal.sync("family", since_ms=wm2)
    assert events == []
    cal.upsert("family", gcal_uid(1), "J tennis 4pm", "", 1000, 2000, "ev_x", ["alex"])
    events, _ = cal.sync("family", since_ms=wm2)
    assert [e["title"] for e in events] == ["J tennis 4pm"]


def test_participant_filter(cal):
    cal.upsert("family", gcal_uid(1), "tennis", "", 1000, 2000, "ev_1", ["alex"])
    cal.upsert("family", gcal_uid(2), "chess", "", 1000, 2000, "ev_2", ["sam"])
    cal.upsert("family", gcal_uid(3), "dinner", "", 1000, 2000, "ev_3", [])
    alex = cal.sync("family", participant="alex")[0]
    assert [e["title"] for e in alex] == ["tennis"]
    family = cal.sync("family", participant="")[0]
    assert len(family) == 3


def test_hard_delete_becomes_tombstone(cal):
    cal.upsert("family", gcal_uid(1), "tennis", "", 1000, 2000, "ev_1", ["alex"])
    cal._lock  # connection alive
    cal._conn.execute("DELETE FROM cal_events WHERE uid = ?", (gcal_uid(1),))
    cal._conn.commit()
    events, _ = cal.sync("family", since_ms=0)
    assert len(events) == 1 and events[0]["deleted"] is True
    # the delta delivers the retraction too
    _, wm = cal.sync("family", since_ms=0)
    events, _ = cal.sync("family", since_ms=wm - 100000)
    assert any(e["deleted"] for e in events)


def test_tombstone_missing_retracts_only_sync_owned(cal):
    cal.upsert("family", gcal_uid(1), "moved event", "", 1000, 2000, "ev_1", ["alex"])
    cal.upsert("family", manual_uid(), "hand-written dinner", "", 1000, 2000, "", [])
    pruned = cal.tombstone_missing("family", keep_uids=[], from_ms=0, to_ms=999999)
    assert pruned == [gcal_uid(1)]
    rows = {e["uid"]: e for e in cal.sync("family")[0]}
    assert rows[gcal_uid(1)]["deleted"] is True
    assert rows[manual_uid()]["deleted"] is False


def test_gcal_rows_in_window_shape_filter(cal):
    cal.upsert("family", gcal_uid(1), "a", "", 5_000, 6_000, "ev_1", [])
    cal.upsert("family", manual_uid(), "b", "", 5_000, 6_000, "ev_2", [])
    rows = cal.gcal_rows_in_window("family", 0, 999_999)
    assert [r["uid"] for r in rows] == [gcal_uid(1)]


def test_pic_put_and_restamp(cal):
    import tempfile, os, time as _t
    with tempfile.TemporaryDirectory() as d:
        cal2, pics = open_stores("sqlite:///" + os.path.join(d, "t.db"))
        cal2.upsert("family", gcal_uid(7), "tennis", "", 1000, 2000, "ev_pic7", ["alex"])
        _t.sleep(0.01)
        # watermark AFTER the upsert: only the pic-put restamp may re-deliver
        _, wm = cal2.sync("family")
        png = _tiny_png()
        rec = pics.put("ev_pic7", png, 176, 176)
        assert rec["mime"] == "image/png"
        assert rec["bytes"] == png
        _t.sleep(0.01)
        redelivered, _ = cal2.sync("family", since_ms=wm)
        assert sorted(e["uid"] for e in redelivered) == [gcal_uid(7)]  # re-stamped for delta
        assert pics.get("ev_pic7")["pic_key"] == "ev_pic7"
        assert hashlib.md5(png).hexdigest() in pics.art_hashes()
        cal2.close(); pics.close()


def _tiny_png() -> bytes:
    import io
    from PIL import Image

    img = Image.new("1", (176, 176), 1)
    for x in range(20, 150):
        img.putpixel((x, 88), 0)
    buf = io.BytesIO()
    img.save(buf, format="PNG", bits=1)
    return buf.getvalue()


def test_relative_db_anchors_to_config_dir(tmp_path):
    """A relative sqlite URL resolves next to the CONFIG file, not the cwd —
    on a shared machine nothing may land outside the user's home/clone."""
    import os
    from family_calendar.config import load_config

    cfg_file = tmp_path / "family-calendar.yaml"
    cfg_file.write_text("database: sqlite:///family_calendar.db\n")
    cwd = tmp_path / "unrelated-cwd"
    cwd.mkdir()
    cfg = load_config(str(cfg_file))
    resolved = cfg.resolve_database()
    assert resolved.startswith("sqlite:///")
    assert os.path.dirname(resolved[len("sqlite:///"):]) == str(tmp_path)
    # absolute urls (and postgres urls) pass through untouched
    assert cfg.resolve_database.__doc__  # sanity: the helper is the anchor point


def test_home_relative_google_token():
    """Google credentials default INSIDE the user's home, never a shared path."""
    from family_calendar.config import GoogleCfg

    g = GoogleCfg()
    assert g.token.startswith("~/.config/family-calendar/")
    assert g.client_secrets.startswith("~/.config/family-calendar/")
    assert os.path.expanduser(g.token).startswith(os.path.expanduser("~"))


def test_resolve_database_passthrough(tmp_path):
    from family_calendar.config import Config

    c = Config()
    c.source_path = str(tmp_path / "cfg.yaml")
    c.database = "postgresql://u:p@db.example:5432/fam"
    assert c.resolve_database() == "postgresql://u:p@db.example:5432/fam"
    c.database = "sqlite:////abs/path/db.sqlite"
    assert c.resolve_database() == "sqlite:////abs/path/db.sqlite"


def test_pic_key_stability():
    assert pic_key_for_uid("abc") == "ev_" + hashlib.sha1(b"abc").hexdigest()[:12]
    assert pic_key_for_uid("abc") == pic_key_for_uid("abc")
    assert pic_key_for_uid("abc") != pic_key_for_uid("abd")


def test_kid_scoped_sync_writes_only_that_kid_and_keeps_the_rest(cal):
    """--kid scopes the WRITE without retracting the other kids' rows."""
    from family_calendar.config import Config, Kid
    from family_calendar.sync import sync

    cfg = Config()
    cfg.kids = [Kid(name="alex", email="alex@example.com"),
                Kid(name="sam", email="sam@example.com")]
    now = int(time.time() * 1000)
    events = [
        {"id": gcal_uid(1), "summary": "A tennis",
         "start": {"dateTime": "2026-12-01T15:00:00-05:00"},
         "end": {"dateTime": "2026-12-01T16:00:00-05:00"},
         "attendees": [{"email": "alex@example.com"}]},
        {"id": gcal_uid(2), "summary": "S chess",
         "start": {"dateTime": "2026-12-01T17:00:00-05:00"},
         "end": {"dateTime": "2026-12-01T18:00:00-05:00"},
         "attendees": [{"email": "sam@example.com"}]},
    ]
    # seed the store with BOTH kids' rows (as an earlier full sync would have)
    sync(cal, cfg, events, dry_run=False, now_ms=now, window_days=14)

    # a kid-scoped run: Google still lists BOTH events, but the run is
    # scoped to alex — only alex's row is written, and sam's row survives
    # (the retraction keep-set stays unfiltered)
    planned, pruned = sync(cal, cfg, events, dry_run=False,
                           now_ms=now, window_days=14, kids=("alex",))
    assert [r["participants"] for r in planned] == [["alex"]]
    assert pruned == []  # sam's row was NOT retracted by alex's scoped run
    rows = {e["uid"]: e for e in cal.sync("family")[0]}
    assert rows[gcal_uid(2)]["deleted"] is False
    assert rows[gcal_uid(2)]["participants"] == ["sam"]
    # a dry run with --kid also reports only the scoped rows
    planned, _ = sync(cal, cfg, events, dry_run=True,
                      now_ms=now, window_days=14, kids=("sam",))
    assert [r["participants"] for r in planned] == [["sam"]]
    # ...but when Google GENUINELY drops an event, a kid-scoped run still
    # retracts it if it was that kid's own (Google lists only alex's event
    # now; sam's event is gone from Google, so keep=[uid1] and uid2 retracts)
    planned, pruned = sync(cal, cfg, events[:1], dry_run=False,
                           now_ms=now, window_days=14, kids=("alex",))
    assert [p["uid"] for p in pruned] == [gcal_uid(2)]


def test_events_for_pics(cal):
    cal.upsert("family", gcal_uid(1), "tennis", "", time.time() * 1000 + 3600_000,
               time.time() * 1000 + 7200_000, "ev_1", ["alex"])
    cal.upsert("family", gcal_uid(2), "past thing", "", 1000, 2000, "ev_2", ["alex"])
    cal.upsert("family", gcal_uid(3), "no pic", "", time.time() * 1000 + 3600_000,
               time.time() * 1000 + 7200_000, "", ["alex"])
    now = int(time.time() * 1000)
    rows = cal.events_for_pics(cutoff_ms=now, now_ms=now)
    assert [r[0] for r in rows] == [gcal_uid(1)]


# ---------------------------------------------------------------------------
# Connection self-healing
#
# A long-lived store keeps ONE connection; when it dies, every later read used
# to fail until the process restarted (on the panel: the calendar stopped
# updating and the pictures vanished).  Each store must reconnect once and
# retry, on both backends.
# ---------------------------------------------------------------------------


def test_sqlite_calendar_store_reopens_a_dead_handle(cal):
    cal.upsert("family", gcal_uid(1), "J tennis", "", 1000, 2000, "ev_x", ["alex"])
    cal._conn.close()  # the handle can no longer be used

    events, _ = cal.sync("family", since_ms=0)

    assert [e["title"] for e in events] == ["J tennis"]
    # and writes work again on the reopened handle
    cal.upsert("family", gcal_uid(2), "chess", "", 1000, 2000, "ev_y", ["alex"])
    assert [e["title"] for e in cal.sync("family", since_ms=0)[0]] == [
        "J tennis", "chess"]


def test_sqlite_pic_store_reopens_a_dead_handle(tmp_path):
    pics = SQLitePicStore(str(tmp_path / "pics.db"))
    pics._conn.close()

    assert pics.keys() == []
    assert pics.get("ev_x") is None


def _fake_psycopg(monkeypatch, rows=None):
    """Bind a scripted psycopg into store_mod; returns its mutable state."""
    class OperationalError(Exception):
        pass

    state = {"connects": 0, "executes": [], "fail": 0, "rows": rows or [],
             "one": (1000,)}

    class _Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql, params=None):
            state["executes"].append(sql)
            if state["fail"] > 0:
                state["fail"] -= 1
                raise OperationalError(
                    "sending prepared query failed: another command is already in progress")

        def fetchone(self):
            return state["one"]

        def fetchall(self):
            return state["rows"]

    class _Conn:
        closed = False
        broken = False

        def cursor(self):
            return _Cursor()

        def close(self):
            self.closed = True

    def connect(dsn, autocommit=False, connect_timeout=None):
        state["connects"] += 1
        state["connect_timeout"] = connect_timeout
        return _Conn()

    fake = type("_FakePsycopg", (), {
        "connect": staticmethod(connect),
        "OperationalError": OperationalError,
    })
    monkeypatch.setattr(store_mod, "psycopg", fake)
    return state


def test_postgres_calendar_store_reconnects_once_and_retries(monkeypatch):
    state = _fake_psycopg(monkeypatch, rows=[
        ("u1", "family", "Swim class", "", 1, 2, False, "swim", ["alex"]),
    ])
    store = store_mod.PostgresCalendarStore("postgresql://lmao:pw@pg:5432/lmao")
    assert state["connects"] == 1
    assert state["connect_timeout"] == store_mod.PG_CONNECT_TIMEOUT_S

    state["fail"] = 1  # the live socket dies: first statement raises
    events, watermark = store.sync("family", since_ms=0)

    assert state["connects"] == 2  # exactly one reconnect
    assert watermark == 1000
    assert [e["uid"] for e in events] == ["u1"]
    # the ensure-schema DDL (incl. triggers) is re-applied on the new connection
    ddl = [s for s in state["executes"] if "CREATE" in s or "DROP TRIGGER" in s]
    assert len(ddl) == 2 * len(store_mod._PG_SETUP)


def test_postgres_pic_store_reconnects_once_and_retries(monkeypatch):
    state = _fake_psycopg(monkeypatch)
    state["one"] = None  # no such pic
    store = store_mod.PostgresPicStore("postgresql://lmao:pw@pg:5432/lmao")

    state["fail"] = 1
    assert store.get("ev_x") is None
    assert state["connects"] == 2


def test_postgres_second_failure_propagates(monkeypatch):
    state = _fake_psycopg(monkeypatch)
    store = store_mod.PostgresCalendarStore("postgresql://lmao:pw@pg:5432/lmao")

    state["fail"] = 2  # dies again right after the reconnect: no retry loop
    with pytest.raises(store_mod.psycopg.OperationalError):
        store.sync("family", since_ms=0)
    assert state["connects"] == 2


def test_postgres_other_errors_are_not_retried(monkeypatch):
    state = _fake_psycopg(monkeypatch)
    store = store_mod.PostgresCalendarStore("postgresql://lmao:pw@pg:5432/lmao")

    def boom(cur):
        raise ValueError("bad SQL")

    with pytest.raises(ValueError):
        store._run(boom)
    assert state["connects"] == 1

