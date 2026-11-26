"""Bundle assembly + wire compatibility with the LMAO protocol."""

import sys
import time

import pytest

from family_calendar.bundle import build_bundle, pick_headline_idx
from family_calendar.proto import lma_messages_pb2 as pb

NOW = 1_700_000_000_000


class FakeRequest:
    def __init__(self, calendar_id="family", since_ms=0, max_events=0, participant=""):
        self.calendar_id = calendar_id
        self.since_ms = since_ms
        self.max_events = max_events
        self.participant = participant


class FakeStore:
    """A minimal CalendarStore stand-in: rows keyed by uid."""

    def __init__(self, rows):
        self.rows = rows
        self.calls = []

    def sync(self, calendar_id, since_ms=0, max_events=0, participant=""):
        self.calls.append(since_ms)
        rows = list(self.rows)
        if since_ms > 0:
            rows = [r for r in rows if r["updated_ms"] > since_ms]
        return rows, NOW + 5


class FakePics:
    def __init__(self, tiles):
        self.tiles = tiles

    def get(self, key):
        tile = self.tiles.get(key)
        return {"tile_1bpp": tile} if tile else None


def ev(uid, title, start, end, deleted=False, pic="", updated_ms=NOW, participants=()):
    return {"uid": uid, "calendar_id": "family", "title": title, "notes": "",
            "start_ms": start, "end_ms": end, "deleted": deleted, "pic": pic,
            "updated_ms": updated_ms, "participants": list(participants)}


def test_full_fetch_drops_past_and_tombstones_sorts_by_start():
    store = FakeStore([
        ev("late", "later event", NOW + 7200_000, NOW + 8000_000, pic="p_late"),
        ev("soon", "soonest", NOW + 600_000, NOW + 3600_000, pic="p_soon"),
        ev("done", "already ended", NOW - 3600_000, NOW - 60_000, pic="p_done"),
        ev("dead", "tombstone", NOW + 600_000, NOW + 3600_000, deleted=True),
    ])
    bundle = build_bundle(store, FakeRequest(since_ms=0), now_ms=NOW)
    assert [e.uid for e in bundle.events] == ["soon", "late"]
    assert bundle.watermark_ms == NOW + 5


def test_headline_carries_the_only_tile():
    tile = b"\xa0" * 2592
    store = FakeStore([
        ev("late", "later", NOW + 7200_000, NOW + 8000_000, pic="p_late"),
        ev("soon", "soon", NOW + 600_000, NOW + 3600_000, pic="p_soon"),
    ])
    pics = FakePics({"p_soon": tile})
    bundle = build_bundle(store, FakeRequest(since_ms=0), pic_store=pics, now_ms=NOW)
    assert [e.uid for e in bundle.events] == ["soon", "late"]
    assert [e.pic_data for e in bundle.events] == [tile, b""]


def test_delta_does_not_crown_a_delta_headline():
    # the delta row is NOT the true headline; its tile must not ride the reply
    tile = b"\xa1" * 2592
    store = FakeStore([
        ev("soon", "true headline", NOW + 600_000, NOW + 3600_000, pic="p_soon"),
        ev("edited", "some later edit", NOW + 7200_000, NOW + 8000_000,
           pic="p_edited", updated_ms=NOW + 9),
    ])
    pics = FakePics({"p_edited": tile, "p_soon": tile})
    bundle = build_bundle(store, FakeRequest(since_ms=NOW + 5),
                          pic_store=pics, now_ms=NOW)
    # the delta carries only the edited row...
    assert [e.uid for e in bundle.events] == ["edited"]
    # ...but its pic_data stays empty because the true headline is "soon"
    assert bundle.events[0].pic_data == b""


def test_delta_carries_tile_for_true_headline_row():
    store = FakeStore([
        ev("soon", "true headline (edited)", NOW + 600_000, NOW + 3600_000,
           pic="p_soon", updated_ms=NOW + 9),
    ])
    pics = FakePics({"p_soon": b"\xa2" * 2592})
    bundle = build_bundle(store, FakeRequest(since_ms=NOW + 5),
                          pic_store=pics, now_ms=NOW)
    assert bundle.events[0].pic_data == b"\xa2" * 2592


def test_wire_compatible_with_lmao_pb2():
    """Our vendored proto serializes bytes the ORIGINAL LMAO stubs parse —
    the contract the RoboDog firmware's C decoder implements."""
    lmao = pytest.importorskip("importlib.util")
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "lma_messages_pb2_lmao", "/home/pondycrane/LMAO/proto/lma_messages_pb2.py")
    if spec is None or spec.loader is None:
        pytest.skip("LMAO checkout not present")
    lmao_pb2 = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(lmao_pb2)
    except Exception:
        pytest.skip("LMAO pb2 not loadable here")

    store = FakeStore([
        ev("soon", "soon", NOW + 600_000, NOW + 3600_000, pic="p_soon"),
    ])
    bundle = build_bundle(store, FakeRequest(since_ms=0),
                          pic_store=FakePics({"p_soon": b"\xa3" * 2592}),
                          now_ms=NOW)
    req = pb.CalendarRequest()
    req.calendar_id = "family"
    req.since_ms = 0
    req.participant = "alex"
    parsed_req = lmao_pb2.CalendarRequest()
    parsed_req.ParseFromString(req.SerializeToString())
    assert (parsed_req.calendar_id, parsed_req.since_ms, parsed_req.participant) == \
        ("family", 0, "alex")

    parsed = lmao_pb2.CalendarBundle()
    parsed.ParseFromString(bundle.SerializeToString())
    assert parsed.calendar_id == "family"
    assert parsed.events[0].uid == "soon"
    assert parsed.events[0].pic_data == b"\xa3" * 2592
    assert parsed.watermark_ms == NOW + 5
