"""Event mapping: kid matching by attendee/title, occasions, pic keys."""

from datetime import datetime, timezone

from family_calendar.config import Config, Kid
from family_calendar.sync import (
    build_event,
    build_pic_key,
    is_family_occasion,
    _to_epoch_ms,
)


def cfg() -> Config:
    c = Config()
    c.kids = [
        Kid(name="alex", email="alex@example.com", aliases=("alexandra",),
            initials=("A",), characters=("pikachu", "eevee")),
        Kid(name="sam", email="sam@example.com", initials=("S",),
            characters=("bluey",)),
    ]
    return c


def test_attendee_email_match():
    row = build_event({
        "id": "abcdefghijklmnopqrst", "summary": "Tennis with the crew",
        "start": {"dateTime": "2026-11-28T15:00:00-05:00"},
        "end": {"dateTime": "2026-11-28T16:00:00-05:00"},
        "attendees": [{"email": "alex@example.com"}, {"email": "other@x.com"}],
    }, cfg())
    assert row is not None
    assert row["participants"] == ["alex"]
    assert row["calendar_id"] == "family"


def test_title_initial_token_match():
    row = build_event({
        "id": "abcdefghijklmnopqrst", "summary": "S ice skating 4pm",
        "start": {"dateTime": "2026-11-28T16:00:00-05:00"},
        "end": {"dateTime": "2026-11-28T17:00:00-05:00"},
    }, cfg())
    assert row is not None and row["participants"] == ["sam"]


def test_title_alias_match():
    row = build_event({
        "id": "abcdefghijklmnopqrst", "summary": "Alexandra's recital",
        "start": {"dateTime": "2026-11-28T18:00:00-05:00"},
        "end": {"dateTime": "2026-11-28T19:00:00-05:00"},
    }, cfg())
    assert row is not None and row["participants"] == ["alex"]


def test_both_kids_and_dedup():
    row = build_event({
        "id": "abcdefghijklmnopqrst", "summary": "A and S playdate",
        "start": {"dateTime": "2026-11-28T10:00:00-05:00"},
        "end": {"dateTime": "2026-11-28T11:00:00-05:00"},
    }, cfg())
    assert row["participants"] == ["alex", "sam"]


def test_chore_without_kid_is_skipped():
    assert build_event({
        "id": "abcdefghijklmnopqrst", "summary": "Recycle",
        "start": {"dateTime": "2026-11-28T06:00:00-05:00"},
        "end": {"dateTime": "2026-11-28T06:05:00-05:00"},
    }, cfg()) is None


def test_family_occasion_without_kid_is_family_wide():
    row = build_event({
        "id": "abcdefghijklmnopqrst", "summary": "Thanksgiving dinner with Avery",
        "start": {"dateTime": "2026-11-26T17:00:00-05:00"},
        "end": {"dateTime": "2026-11-26T20:00:00-05:00"},
    }, cfg())
    assert row is not None
    assert row["participants"] == []
    assert row["pic"] != ""


def test_all_day_event_is_local_midnight():
    row = build_event({
        "id": "abcdefghijklmnopqrst", "summary": "A school trip",
        "start": {"date": "2026-12-01"}, "end": {"date": "2026-12-01"},
    }, cfg())
    ms = _to_epoch_ms("2026-12-01", True, "America/New_York")
    assert row["start_ms"] == ms
    assert row["end_ms"] == ms + 1
    dt = datetime.fromtimestamp(ms / 1000, tz=timezone.utc)
    assert dt.hour == 5 and dt.minute == 0  # EST midnight == 05:00 UTC


def test_pic_key_is_stable_per_uid():
    assert build_pic_key("abc") == build_pic_key("abc")
    assert build_pic_key("abc").startswith("ev_")
    row = build_event({
        "id": "abcdefghijklmnopqrst", "summary": "A piano",
        "start": {"dateTime": "2026-11-28T15:00:00-05:00"},
        "end": {"dateTime": "2026-11-28T16:00:00-05:00"},
    }, cfg())
    assert row["pic"] == build_pic_key("abcdefghijklmnopqrst")


def test_occasion_words():
    assert is_family_occasion("Family game night")
    assert not is_family_occasion("Water softener salt")
