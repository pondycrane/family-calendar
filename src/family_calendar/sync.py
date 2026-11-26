"""Sync Google Calendar events into the family calendar store.

Fetches the configured Google calendar for events in the window, maps each
tracked kid's events (or family-wide occasions) to a ``cal_events`` row, and
upserts idempotently into the store the displays read.  The kids, their
emails/aliases/initials, the calendar id, the timezone, the database and the
Google token all come from the :class:`~family_calendar.config.Config` —
nothing site-specific is hardcoded here.

Identity / dedup
----------------
- ``uid`` = the Google event/instance id (``events.list(..., singleEvents=True)``
  expands recurring masters into per-occurrence ids, so each occurrence is its
  own row — exactly what the kids' display shows).
- Upsert is ``ON CONFLICT (uid)`` (see ``CalendarStore.upsert``), so reruns
  refresh times/participants without duplicating.
- **Retraction.**  Upsert alone is additive, so a Google occurrence that MOVED
  or was re-created keeps its old ``uid`` row behind and the panel showed the
  same event twice (old time + old title, new time + new title).  After the
  upserts, every sync-owned row starting inside the window whose id Google no
  longer lists is tombstoned (``CalendarStore.tombstone_missing``); the
  tombstone trigger stamps ``updated_ms`` so clients receive the retraction as
  a delta.  Sync-owned is decided by the uid SHAPE
  (``store.GCAL_UID_PATTERN``: Google's base32hex ids, optionally with
  ``_YYYYMMDDTHHMMSSZ``), so an operator's hand-written row is never deleted.
- ``pic`` is a stable per-event key (``ev_<sha1(uid)[:12]>``) so the picture
  pipeline generates/targets the same key across runs.

Kid matching
------------
A kid is "on" an event if they are (a) an attendee by email or (b) identified
by the title fallback: their name or an alias as a substring of the summary
(:meth:`~family_calendar.config.Kid.name_tokens`), or one of their initials as
a standalone title token.  A no-kid event is kept as FAMILY-WIDE
(``participants = []``) when its title names an occasion
(:data:`FAMILY_OCCASION_WORDS`) — the family panel shows it, the participant
filter keeps it off the kid panels, and the pics stage (which requires a
participant) leaves it artless rather than drawing a kid's cartoon character
on it — and skipped when it is a chore, so the household's recurring cadence
never occupies a slot.

Ported from pondycrane/LMAO (``tools/calendar_sync.py``).
"""

from __future__ import annotations

import os
import sys
import time
from datetime import datetime, timezone

from .config import Config
from .gcal import fetch_events, force_ipv4
from .store import pic_key_for_uid, open_calendar_store

# A FAMILY-WIDE event has no kid on it: the household's own occasion
# ("Thanksgiving dinner with Avery" invites the two parents only).  The panel
# is a family calendar, so it must reach the family panel; but the same
# calendar carries the household's chores ("Recycle", "water softener"), which
# would permanently occupy a slot.  With no semantic model in this path, the
# title is the signal: a no-kid event is stored as family-wide only when its
# summary names an OCCASION.  Family-wide rows carry ``participants = []``, so
# the server's participant filter keeps them off every kid panel and shows
# them in family mode only, and the pics stage (which requires a participant)
# leaves them artless rather than drawing a kid's cartoon character on them.
FAMILY_OCCASION_WORDS: tuple[str, ...] = (
    "dinner", "lunch", "supper", "party", "birthday", "celebration",
    "thanksgiving", "christmas", "easter", "holiday", "new year",
    "picnic", "bbq", "barbecue", "gathering", "reunion", "wedding",
    "anniversary", "vacation", "trip", "outing", "movie", "show",
    "concert", "playdate", "game night", "family",
)


def is_family_occasion(title: str) -> bool:
    """True when a no-kid event's title names a family occasion, not a chore."""
    low = title.lower()
    return any(word in low for word in FAMILY_OCCASION_WORDS)


def build_pic_key(uid: str) -> str:
    """Stable per-event picture key: ``ev_<sha1(uid)[:12]>`` (see the store)."""
    return pic_key_for_uid(uid)


def _to_epoch_ms(value: str, is_date_only: bool, tz_name: str) -> int:
    """Convert a Google ``dateTime``/``date`` to epoch milliseconds.

    ``dateTime`` carries an offset already; ``date`` (all-day) has none, so we
    assume the family timezone at local midnight.
    """
    if not is_date_only:
        # value like 2026-10-17T17:00:00-04:00
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return int(dt.timestamp() * 1000)
    from zoneinfo import ZoneInfo

    d = datetime.fromisoformat(value)  # YYYY-MM-DD
    midnight = datetime(
        d.year, d.month, d.day, tzinfo=ZoneInfo(tz_name)
    )
    return int(midnight.timestamp() * 1000)


def _participants_for(attendee_emails: list[str], cfg: Config) -> list[str]:
    kids = [
        kid.name for kid in cfg.kids
        if kid.email and kid.email.lower() in {a.lower() for a in attendee_emails}
    ]
    # deterministic ordering for stable EQ across reruns
    return sorted(kids)


def _kids_from_title(title: str, cfg: Config) -> list[str]:
    """Kids identifiable from an event summary (name/alias or initial token)."""
    low = title.lower()
    tokens = title.split()
    kids: set[str] = set()
    for kid in cfg.kids:
        if any(tok in low for tok in kid.name_tokens()):
            kids.add(kid.name)
        for token in tokens:
            if token in kid.initials:
                kids.add(kid.name)
    return sorted(kids)


def build_event(event: dict, cfg: Config) -> dict | None:
    """Map a Google event dict to a cal_events row (or None to skip it).

    A kid is "on" the event if they are (a) an attendee by email or (b)
    identified by the title fallback (name/alias or initial).  A no-kid event
    is kept as FAMILY-WIDE (``participants = []``) when its title names an
    occasion (see :func:`is_family_occasion`) -- the family panel shows it,
    the participant filter keeps it off the kid panels -- and skipped when it
    is a chore, so the household's recurring cadence never occupies a slot.
    """
    summary = event.get("summary", "")
    attendees = [a.get("email", "") for a in event.get("attendees", [])]
    participants = sorted(
        set(_participants_for(attendees, cfg)) | set(_kids_from_title(summary, cfg))
    )
    if not participants and not is_family_occasion(summary):
        return None

    uid = event.get("id", "")
    if not uid:
        return None

    start = event.get("start", {}) or {}
    end = event.get("end", {}) or {}
    start_date = start.get("date")
    start_dt = start.get("dateTime")
    end_date = end.get("date")
    end_dt = end.get("dateTime")

    tz_name = cfg.timezone
    if start_dt:
        start_ms = _to_epoch_ms(start_dt, False, tz_name)
        end_ms = _to_epoch_ms(end_dt or start_dt, False, tz_name)
    elif start_date:
        start_ms = _to_epoch_ms(start_date, True, tz_name)
        end_ms = _to_epoch_ms(end_date or start_date, True, tz_name) + 1
    else:
        start_ms = end_ms = 0

    if end_ms < start_ms:
        end_ms = start_ms

    return {
        "uid": uid,
        "calendar_id": cfg.calendar_id,
        "title": summary or "(untitled)",
        "notes": event.get("description", "") or "",
        "start_ms": start_ms,
        "end_ms": end_ms,
        "pic": build_pic_key(uid),
        "participants": participants,
    }


def sync(store, cfg: Config, events: list[dict], dry_run: bool, now_ms: int,
         window_days: int, kids: tuple[str, ...] = ()) -> tuple[list[dict], list[dict]]:
    """Upsert mapped events, then retract sync-owned rows Google dropped.

    Returns ``(planned_rows, pruned_rows)``.  Upsert alone is additive: a
    Google occurrence that MOVED or was re-created keeps its old ``uid`` row
    behind (the upsert only touches ids it is handed), so the panel showed the
    same event twice — once at the old time with the old title, once at the
    new one.  Google is the source of truth for the window, so every sync-owned
    row starting inside it whose id Google no longer lists is tombstoned.

    "Sync-owned" is decided by the uid SHAPE (``store.GCAL_UID_PATTERN``)
    in the store query, so an operator's hand-written row is never retracted.

    ``kids`` scopes the WRITE to those family members: only rows whose
    participants include one of them are upserted.  The retraction keep-set
    stays UNFILTERED — a ``--kid alex`` run must never tombstone sam's rows
    just because this run only wrote alex's.
    """
    want = {k.strip().lower() for k in kids if k and k.strip()}
    planned = []
    for ev in events:
        row = build_event(ev, cfg)
        if row is None:
            continue
        if want and not want.intersection(row["participants"]):
            continue
        planned.append(row)
        if not dry_run:
            store.upsert(
                calendar_id=row["calendar_id"], uid=row["uid"],
                title=row["title"], notes=row["notes"],
                start_ms=row["start_ms"], end_ms=row["end_ms"],
                pic=row["pic"], participants=row["participants"],
            )

    to_ms = now_ms + window_days * 86_400_000
    # keep = EVERY id Google lists (unfiltered), so a kid-scoped run never
    # retracts the rows it did not write.
    keep = [ev["id"] for ev in events if ev.get("id")]
    if dry_run:
        existing = store.gcal_rows_in_window(cfg.calendar_id, now_ms, to_ms)
        keep_set = set(keep)
        return planned, [r for r in existing if r["uid"] not in keep_set]

    pruned = store.tombstone_missing(cfg.calendar_id, keep, now_ms, to_ms)
    return planned, [{"uid": u} for u in pruned]


def run_sync(cfg: Config, dry_run: bool = False, window_days: int | None = None,
             token: str | None = None, kids: tuple[str, ...] = ()) -> int:
    """Fetch from Google and sync into the store; returns a process exit code.

    The Google fetch is pointed at ``token`` (else ``cfg.google.token``, with
    ``~`` expanded), ``cfg.google.calendar``; ``window_days`` overrides
    ``cfg.window_days`` when given.  ``kids`` scopes the run to those family
    members (names must exist in the config's kids list).
    """
    force_ipv4()  # host quirk: prefer IPv4 where AAAA routes are broken

    known = {k.name.lower() for k in cfg.kids}
    for k in kids:
        if k.strip().lower() not in known:
            print(f"ERROR: kid {k!r} is not in the config's kids list "
                  f"({', '.join(sorted(known)) or 'none configured'})",
                  file=sys.stderr)
            return 1

    days = cfg.window_days if window_days is None else window_days
    token_path = os.path.expanduser(token or cfg.google.token)

    # One instant for BOTH the fetch's timeMin and the prune window, so the
    # keep-set cannot straddle the boundary.
    now_ms = int(time.time() * 1000)

    try:
        events = fetch_events(token_path, days, now_ms, cfg.google.calendar)
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR: Google fetch failed: {exc}", file=sys.stderr)
        return 1

    try:
        store = open_calendar_store(cfg.resolve_database())
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR: cannot open calendar store ({cfg.database}): {exc}",
              file=sys.stderr)
        return 1

    fmt = "PLAN" if dry_run else "UPSERT"
    scope = f" (kids: {', '.join(kids)})" if kids else ""
    print(f"=== {fmt}: {len(events)} matching Google event(s) in next {days}d{scope} ===")
    want = {k.strip().lower() for k in kids if k and k.strip()}
    for ev in events:
        row = build_event(ev, cfg)
        if row is None:
            continue
        if want and not want.intersection(row["participants"]):
            continue
        st = datetime.fromtimestamp(row["start_ms"] / 1000,
                                    tz=timezone.utc).isoformat()
        print(
            f"  {row['uid']:<34} {st}  {','.join(row['participants']):<14} "
            f"pic={row['pic']}  {row['title']}"
        )

    planned, pruned = sync(store, cfg, events, dry_run, now_ms, days, kids=kids)
    for r in pruned:
        print(f"  RETRACT {r['uid']}")
    store.close()

    if dry_run:
        print(f"=== plan: {len(planned)} upsert(s), {len(pruned)} retraction(s) ===")
    else:
        print(f"=== wrote {len(planned)} row(s), retracted {len(pruned)} ===")
    return 0
