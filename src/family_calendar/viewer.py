"""A tiny stdlib web viewer for the family calendar.

One process, no dependencies: the same store the RoboDog panel reads over
framed TCP, presented for humans and agents in a browser.

Routes:

- ``GET /``                    HTML dashboard — upcoming events per kid + family
- ``GET /pic/<key>.png``       the stored 1-bit PNG tile for an event's ``pic``
- ``GET /api/events``          JSON delta sync (``?since_ms=&participant=&max_events=``
                               &calendar_id=``) — the same store.sync() contract
                               the panel protocol speaks, for student-built clients
- ``GET /api/event/<uid>``     one event as JSON
- ``GET /healthz``             liveness

Run with ``family-calendar serve`` (also starts the panel's TCP service).
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

_logger = logging.getLogger(__name__)

_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<style>
  :root {{ color-scheme: light dark; }}
  body {{ font-family: system-ui, sans-serif; margin: 0 auto; max-width: 860px; padding: 1rem; }}
  h1 {{ font-size: 1.3rem; }} h2 {{ font-size: 1.05rem; margin-top: 1.5rem; }}
  .ev {{ display: flex; gap: .8rem; align-items: center; padding: .45rem 0;
        border-bottom: 1px solid color-mix(in srgb, currentColor 15%, transparent); }}
  .ev img {{ width: 72px; height: 72px; image-rendering: pixelated; border-radius: 4px;
            background: #fff; border: 1px solid #ccc; }}
  .when {{ font-variant-numeric: tabular-nums; opacity: .75; white-space: nowrap; }}
  .kids {{ font-size: .8rem; opacity: .7; }}
  .empty {{ opacity: .6; font-style: italic; }}
  footer {{ margin-top: 2rem; font-size: .8rem; opacity: .6; }}
</style></head><body>
<h1>{title}</h1>
{body}
<footer>family-calendar · JSON: <code>/api/events?since_ms=0</code> · panel TCP :{tcp_port}</footer>
</body></html>"""


class CalendarViewer:
    """WSGI-less request handler bound to open stores + config."""

    def __init__(self, cfg: Any, cal_store: Any, pic_store: Any) -> None:
        self.cfg = cfg
        self.cal = cal_store
        self.pics = pic_store

    # -- data shaping -------------------------------------------------------

    def upcoming(self, participant: str = "", limit: int = 60) -> list[dict[str, Any]]:
        events, _wm = self.cal.sync(
            calendar_id=self.cfg.calendar_id, since_ms=0,
            max_events=max(limit * 4, 100), participant=participant)
        now_ms = int(datetime.now(tz=timezone.utc).timestamp() * 1000)
        live = [e for e in events
                if not e["deleted"] and (e.get("end_ms") or 0) >= now_ms]
        live.sort(key=lambda e: e["start_ms"])
        return live[:limit]

    def _fmt(self, ev: dict[str, Any]) -> str:
        tz = ZoneInfo(self.cfg.timezone)
        s = datetime.fromtimestamp(ev["start_ms"] / 1000, tz=tz)
        e = datetime.fromtimestamp(max(ev["end_ms"] - 1, ev["start_ms"]) / 1000, tz=tz)
        day = s.strftime("%a %b %d")
        if ev["start_ms"] and s.hour == 0 and s.minute == 0 and (ev["end_ms"] - ev["start_ms"]) >= 86_399_000:
            return f"{day} · all day"
        return f"{day} · {s.strftime('%H:%M')}–{e.strftime('%H:%M')}"

    # -- rendering ----------------------------------------------------------

    def render_page(self) -> str:
        out = []
        first = True
        for section, kid in [("Family", None), *[(k.name, k) for k in self.cfg.kids]]:
            events = self.upcoming(participant=kid.name if kid else "")
            if not first:
                pass
            out.append(f"<h2>{section}</h2>")
            if not events:
                out.append('<p class="empty">nothing upcoming — run '
                           "<code>family-calendar sync</code></p>")
            for ev in events:
                img = (f'<img src="/pic/{ev["pic"]}.png" alt="">' if ev["pic"] else "")
                kids = (f'<div class="kids">{", ".join(ev["participants"])}</div>'
                        if ev["participants"] else "")
                out.append(
                    f'<div class="ev">{img}<div><b>{_html_escape(ev["title"])}</b>'
                    f'{kids}</div><div class="when">{self._fmt(ev)}</div></div>')
            first = False
        return _PAGE.format(title="Family calendar", body="\n".join(out),
                            tcp_port=self.cfg.server.tcp_port)

    def api_events(self, qs: dict[str, list[str]]) -> tuple[int, str]:
        since_ms = int((qs.get("since_ms") or ["0"])[0] or 0)
        max_events = int((qs.get("max_events") or ["0"])[0] or 0)
        participant = (qs.get("participant") or [""])[0]
        calendar_id = (qs.get("calendar_id") or [self.cfg.calendar_id])[0]
        events, watermark = self.cal.sync(
            calendar_id=calendar_id, since_ms=since_ms,
            max_events=max_events, participant=participant)
        return 200, json.dumps(
            {"calendar_id": calendar_id, "watermark_ms": watermark,
             "events": [_api_event(e) for e in events]},
            indent=2)


def _api_event(e: dict[str, Any]) -> dict[str, Any]:
    return {k: e[k] for k in
            ("uid", "calendar_id", "title", "notes", "start_ms", "end_ms",
             "deleted", "pic", "participants")}


def _html_escape(s: str) -> str:
    return (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def make_handler(viewer: CalendarViewer):
    class Handler(BaseHTTPRequestHandler):
        server_version = "family-calendar/0.1"

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802 - stdlib naming
            parsed = urlparse(self.path)
            try:
                if parsed.path in ("/", ""):
                    self._send(200, viewer.render_page().encode(), "text/html; charset=utf-8")
                elif parsed.path == "/healthz":
                    self._send(200, b"ok", "text/plain")
                elif parsed.path.startswith("/pic/") and parsed.path.endswith(".png"):
                    key = parsed.path[len("/pic/"):-len(".png")]
                    rec = viewer.pics.get(key)
                    if rec is None:
                        self._send(404, b"no such pic\n", "text/plain")
                    else:
                        self._send(200, rec["bytes"], rec.get("mime", "image/png"))
                elif parsed.path == "/api/events":
                    code, body = viewer.api_events(parse_qs(parsed.query))
                    self._send(code, body.encode(), "application/json")
                else:
                    self._send(404, b"not found\n", "text/plain")
            except Exception:  # noqa: BLE001
                _logger.exception("viewer request failed: %s", self.path)
                self._send(500, b"internal error\n", "text/plain")

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            _logger.debug("viewer: " + format, *args)

    return Handler


def make_http_server(viewer: CalendarViewer, host: str, port: int) -> ThreadingHTTPServer:
    return ThreadingHTTPServer((host, port), make_handler(viewer))
