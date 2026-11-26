"""Framed-TCP family-calendar read service for the RoboDog display.

Ported from pondycrane/LMAO ``lma_core/calendar_tcp_api.py``.  The native
(ESP-IDF) RoboDog panel skips HTTP entirely and reads the family calendar
over a tiny framed-TCP service, reusing the exact wire messages
(CalendarRequest / CalendarBundle, package ``lma``):

    client ──(TCP :4247)──▶ server
      [4-byte big-endian length][CalendarRequest protobuf bytes]
      (a zero-length frame = defaults: calendar_id "family", since_ms 0)
    server ──▶ client
      [4-byte big-endian length][CalendarBundle protobuf bytes]

Framing is plain length-prefixing (no HTTP/2, no gRPC), so the ESP32 side is
a lwIP socket + a protobuf decoder.  Read-only against the same CalendarStore
the web viewer uses; the trust model is the home LAN (no auth on purpose —
do not expose this port to the internet).

Bundle assembly is NOT duplicated here: ``bundle.build_bundle`` is the single
assembler shared with the web JSON API.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Any

from .bundle import build_bundle
from .proto import lma_messages_pb2 as pb

_logger = logging.getLogger(__name__)

# Upper bound for one request/reply frame (a family calendar delta is tiny;
# this only guards against a corrupt length prefix).
_MAX_FRAME = 1 << 20  # 1 MiB

_HEADER = 4


def _frame(payload: bytes) -> bytes:
    return len(payload).to_bytes(_HEADER, "big") + payload


async def _read_frame(reader: asyncio.StreamReader) -> bytes:
    head = await reader.readexactly(_HEADER)
    length = int.from_bytes(head, "big")
    if length > _MAX_FRAME:
        raise ValueError(f"calendar frame too large ({length} bytes)")
    if length == 0:
        return b""
    return await reader.readexactly(length)


async def _sync_to_bundle(
    store: Any,
    request: pb.CalendarRequest,
    pic_store: Any = None,
    weather: Any = None,
) -> bytes:
    """Run a delta sync and serialize a CalendarBundle reply frame payload.

    ``weather`` is a ``weather.WeatherProvider`` (or None when the deployment
    has no location configured); its blocking snapshot is fetched off the
    event loop.
    """
    snapshot = await weather.asnapshot() if weather is not None else None
    bundle = build_bundle(store, request, pic_store=pic_store,
                          weather=snapshot)
    return bundle.SerializeToString()


async def _handle_conn(reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                       store: Any, pic_store: Any = None,
                       weather: Any = None) -> None:
    peer = writer.get_extra_info("peername")
    try:
        _logger.debug("calendar TCP client connected: %s", peer)
        data = await _read_frame(reader)
        req = pb.CalendarRequest()
        if data:
            req.ParseFromString(data)
        payload = await _sync_to_bundle(store, req, pic_store, weather)
        writer.write(_frame(payload))
        await writer.drain()
        _logger.debug("calendar TCP reply (%d event-bytes) → %s", len(payload), peer)
    except asyncio.IncompleteReadError:
        _logger.debug("calendar TCP client disconnected mid-frame: %s", peer)
    except Exception:  # noqa: BLE001 - never crash the listener
        _logger.exception("calendar TCP request failed from %s", peer)
    finally:
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()


async def start_calendar_tcp_server(
    store: Any,
    host: str = "0.0.0.0",
    port: int = 4247,
    pic_store: Any = None,
    weather: Any = None,
) -> asyncio.AbstractServer:
    """Start the framed-TCP calendar read service. Returns the ``Server``.

    ``pic_store`` attaches the headline event's 1-bit tile; ``weather`` (a
    ``weather.WeatherProvider``) attaches current conditions + per-event
    forecasts.  Both None leaves the reply byte-identical to a
    pre-weather/pre-picture server.
    """
    server = await asyncio.start_server(
        lambda r, w: _handle_conn(r, w, store, pic_store, weather),
        host,
        port,
    )
    _logger.info("Calendar TCP read service listening on %s:%d", host, port)
    return server
