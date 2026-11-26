"""Google Calendar fetch layer.

One job: given an authorized-user token, return the raw Google event dicts in
the upcoming window (``singleEvents=True``, so recurring masters are expanded
into per-occurrence ids).  Mapping to store rows and the keep/tombstone
decision live in :mod:`family_calendar.sync`.

Future-only (no backfill): ``timeMin`` is ``now_ms`` — the SAME instant the
caller prunes against — so the keep-set and the prune window cannot disagree
by a few milliseconds.

The ``google.oauth2`` / ``googleapiclient`` imports are lazy (inside
:func:`fetch_events`): importing this module costs nothing on hosts where the
Google client libraries are not installed, and only a real fetch needs them.

Ported from pondycrane/LMAO (``tools/calendar_sync.py``).
"""

from __future__ import annotations

from datetime import datetime, timezone


def force_ipv4() -> None:
    """Prefer IPv4 answers when resolving API hosts.

    On hosts without an IPv6 default route (some Raspberry Pi / SBC setups),
    ``getaddrinfo`` returns AAAA records first and some HTTP clients fail with
    ENETUNREACH instead of falling back to IPv4.  Reordering so AF_INET comes
    first keeps the Google fetch working there (and is harmless on dual-stack
    hosts).
    """
    import socket

    orig = socket.getaddrinfo

    def _shim(host, port, *args, **kwargs):
        results = orig(host, port, *args, **kwargs)
        return sorted(results, key=lambda r: r[0] != socket.AF_INET)

    socket.getaddrinfo = _shim


def fetch_events(token_path: str, window_days: int, now_ms: int,
                 calendar: str = "primary") -> list[dict]:
    """Return upcoming Google event dicts (singleEvents) in the window.

    Fetches all events in the window (a family calendar is small) and lets
    ``sync.build_event`` decide which matter — both attendee-matched and
    title-heuristic-matched events are considered.  ``calendar`` selects which
    Google calendar to read (``primary`` by default).
    """
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build

    creds = Credentials.from_authorized_user_file(token_path)
    service = build("calendar", "v3", credentials=creds)

    tmin = datetime.fromtimestamp(now_ms / 1000, tz=timezone.utc).isoformat()
    tmax = datetime.fromtimestamp(
        (now_ms + window_days * 86_400_000) / 1000, tz=timezone.utc
    ).isoformat()

    out = []
    page_token = None
    while True:
        res = service.events().list(
            calendarId=calendar, timeMin=tmin, timeMax=tmax,
            maxResults=250, singleEvents=True, orderBy="startTime",
            pageToken=page_token,
        ).execute()
        out.extend(res.get("items", []))
        page_token = res.get("nextPageToken")
        if not page_token:
            break
    return out
