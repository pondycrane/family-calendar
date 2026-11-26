"""The ``family-calendar`` command line.

    family-calendar init    write a config template to start from
    family-calendar auth    one-time Google OAuth (writes the token file)
    family-calendar sync    Google Calendar -> the store (use --dry-run first)
    family-calendar pics    pick + store line-art tiles for kid events
    family-calendar add     add a manual event (test without Google)
    family-calendar list    print upcoming events
    family-calendar serve   framed-TCP panel service + web viewer
    family-calendar pics-add  store one tile by hand (--key --source)

Everything reads the same YAML config (see ``init``).  Env overrides:
FC_CONFIG (config path), FC_DB (database url), FC_WEATHER_LAT/LON/TTL_S.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
import time
from datetime import datetime, timedelta

from .config import Config, find_config, load_config, write_template


def _add_config_arg(p: argparse.ArgumentParser) -> None:
    p.add_argument("--config", help="YAML config path (default: ./family-calendar.yaml)")


def cmd_init(args: argparse.Namespace) -> int:
    path = args.path or find_config(args.config) or "family-calendar.yaml"
    try:
        write_template(path)
    except FileExistsError:
        print(f"{path} already exists — edit it or remove it first", file=sys.stderr)
        return 1
    print(f"wrote {path} — edit the kids, then run 'family-calendar auth'")
    return 0


def cmd_auth(args: argparse.Namespace) -> int:
    """One-time Google OAuth: writes an authorized-user token JSON."""
    cfg = load_config(args.config)
    secrets = os.path.expanduser(cfg.google.client_secrets)
    token_path = os.path.expanduser(cfg.google.token)
    if not os.path.exists(secrets):
        print(
            f"no OAuth client secrets at {secrets}\n"
            "Create one: https://console.cloud.google.com/apis/credentials\n"
            "  -> Create Credentials -> OAuth client ID -> Desktop app -> Download JSON\n"
            "  (Calendar API must be enabled for the project)",
            file=sys.stderr,
        )
        return 1
    try:
        from google_auth_oauthlib.flow import InstalledAppFlow
    except ImportError:
        print("google-auth-oauthlib missing — pip install 'family-calendar[google]'",
              file=sys.stderr)
        return 1
    os.makedirs(os.path.dirname(token_path) or ".", exist_ok=True)
    flow = InstalledAppFlow.from_client_secrets_file(
        secrets, scopes=["https://www.googleapis.com/auth/calendar.readonly"])
    creds = flow.run_local_server(port=0)
    with open(token_path, "w") as f:
        f.write(creds.to_json())
    print(f"token written to {token_path}")
    return 0


def cmd_sync(args: argparse.Namespace) -> int:
    from .sync import run_sync

    cfg = load_config(args.config)
    if not args.dry_run and not args.yes:
        print("this WRITES events to the store (they go live on every display); "
              "use --dry-run first, or --yes to skip this prompt")
        if input("continue? [y/N] ").strip().lower() not in ("y", "yes"):
            return 1
    return run_sync(cfg, dry_run=args.dry_run, window_days=args.window_days,
                    token=args.token, kids=tuple(args.kid))


def cmd_pics(args: argparse.Namespace) -> int:
    from .pics import run_pics

    cfg = load_config(args.config)
    return run_pics(cfg, dry_run=args.dry_run, force=args.force,
                    since_days=args.since_days, limit=args.limit,
                    keys=tuple(args.key), kids=tuple(args.kid))


def cmd_add(args: argparse.Namespace) -> int:
    """Add a manual event (no Google): the fastest way to test end-to-end."""
    from .store import open_calendar_store, pic_key_for_uid

    cfg = load_config(args.config)
    start = datetime.fromisoformat(args.start).timestamp()
    end = start + args.duration_min * 60
    uid = f"manual-{int(start * 1000)}-{abs(hash(args.title)) % 10000:04d}"
    kids = [k.strip() for k in args.kids.split(",") if k.strip()] if args.kids else []
    for k in kids:
        if cfg.kid(k) is None:
            print(f"warning: {k!r} is not in the config's kids list", file=sys.stderr)
    store = open_calendar_store(cfg.resolve_database())
    try:
        store.upsert(
            calendar_id=cfg.calendar_id, uid=uid, title=args.title,
            notes=args.notes, start_ms=int(start * 1000), end_ms=int(end * 1000),
            pic=pic_key_for_uid(uid) if kids else "", participants=sorted(kids))
        print(f"added {uid}: {args.title} for {','.join(kids) or '(family)'}")
    finally:
        store.close()
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    from .viewer import CalendarViewer
    from .store import open_stores

    cfg = load_config(args.config)
    cal, pics = open_stores(cfg.resolve_database())
    v = CalendarViewer(cfg, cal, pics)
    try:
        for section, kid in [("Family", None), *[(k.name, k) for k in cfg.kids]]:
            print(f"== {section}")
            events = v.upcoming(participant=kid.name if kid else "")
            if not events:
                print("  (nothing upcoming)")
            for ev in events:
                print(f"  {v._fmt(ev)}  {ev['title']}"
                      + (f"  [{','.join(ev['participants'])}]" if ev["participants"] else ""))
    finally:
        cal.close()
        pics.close()
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    """Run the panel's framed-TCP service and the web viewer in one process."""
    from .store import open_stores
    from .tcp_api import start_calendar_tcp_server
    from .viewer import CalendarViewer, make_http_server
    from .weather import from_config as weather_from_config

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = load_config(args.config)
    cal, pics = open_stores(cfg.resolve_database())
    wx = weather_from_config(cfg.weather) if cfg.weather.enabled() else None

    async def run() -> int:
        try:
            tcp = await start_calendar_tcp_server(
                cal, host=cfg.server.tcp_host, port=cfg.server.tcp_port,
                pic_store=pics, weather=wx)
        except OSError as exc:
            print(f"ERROR: cannot bind the panel TCP service on "
                  f"{cfg.server.tcp_host}:{cfg.server.tcp_port} ({exc}) — "
                  f"another user's serve is probably using it; change "
                  f"server.tcp_port in YOUR config", file=sys.stderr)
            return 1
        try:
            web = make_http_server(CalendarViewer(cfg, cal, pics),
                                   cfg.server.web_host, cfg.server.web_port)
        except OSError as exc:
            tcp.close()
            print(f"ERROR: cannot bind the web viewer on "
                  f"{cfg.server.web_host}:{cfg.server.web_port} ({exc}) — "
                  f"another user's serve is probably using it; change "
                  f"server.web_port in YOUR config", file=sys.stderr)
            return 1
        loop = asyncio.get_running_loop()
        web_task = loop.run_in_executor(None, web.serve_forever)
        print(f"panel TCP  : {cfg.server.tcp_host}:{cfg.server.tcp_port}"
              f"  (point the RoboDog's server_host here)")
        print(f"web viewer : http://{cfg.server.web_host}:{cfg.server.web_port}/")
        try:
            await web_task
        finally:
            tcp.close()
            web.shutdown()
        return 0

    rc = 0
    try:
        rc = asyncio.run(run())
    except KeyboardInterrupt:
        pass
    finally:
        cal.close()
        pics.close()
    return rc


def cmd_pics_add(args: argparse.Namespace) -> int:
    from .pics_tool import run_add

    cfg = load_config(args.config)
    return run_add(cfg, key=args.key, source=args.source, size=args.size,
                   threshold=args.threshold, out=args.out)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="family-calendar", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("init", help="write a config template")
    sp.add_argument("path", nargs="?", help="where to write (default ./family-calendar.yaml)")
    _add_config_arg(sp)
    sp.set_defaults(fn=cmd_init)

    sp = sub.add_parser("auth", help="one-time Google OAuth")
    _add_config_arg(sp)
    sp.set_defaults(fn=cmd_auth)

    sp = sub.add_parser("sync", help="Google Calendar -> store")
    _add_config_arg(sp)
    sp.add_argument("--dry-run", action="store_true", help="print the plan, write nothing")
    sp.add_argument("--yes", action="store_true", help="skip the write confirmation")
    sp.add_argument("--window-days", type=int)
    sp.add_argument("--token", help="Google token path override")
    sp.add_argument("--kid", action="append", default=[], metavar="NAME",
                    help="scope the run to this family member (repeatable; "
                         "name must exist in the config's kids list)")
    sp.set_defaults(fn=cmd_sync)

    sp = sub.add_parser("pics", help="fetch/store kid-event tiles")
    _add_config_arg(sp)
    sp.add_argument("--dry-run", action="store_true")
    sp.add_argument("--force", action="store_true", help="regenerate existing tiles")
    sp.add_argument("--since-days", type=int, default=0)
    sp.add_argument("--limit", type=int, default=0)
    sp.add_argument("--key", action="append", default=[], metavar="PIC_KEY")
    sp.add_argument("--kid", action="append", default=[], metavar="NAME",
                    help="scope the run to this family member (repeatable)")
    sp.set_defaults(fn=cmd_pics)

    sp = sub.add_parser("add", help="add a manual event (no Google)")
    _add_config_arg(sp)
    sp.add_argument("--title", required=True)
    sp.add_argument("--start", required=True, help="ISO datetime, e.g. 2026-11-28 15:00")
    sp.add_argument("--duration-min", type=int, default=60)
    sp.add_argument("--kids", help="comma-separated participant kid names")
    sp.add_argument("--notes", default="")
    sp.set_defaults(fn=cmd_add)

    sp = sub.add_parser("list", help="print upcoming events")
    _add_config_arg(sp)
    sp.set_defaults(fn=cmd_list)

    sp = sub.add_parser("serve", help="panel TCP service + web viewer")
    _add_config_arg(sp)
    sp.add_argument("--verbose", action="store_true")
    sp.set_defaults(fn=cmd_serve)

    sp = sub.add_parser("pics-add", help="store one tile by hand")
    _add_config_arg(sp)
    sp.add_argument("--key", required=True, help="the event's pic key")
    sp.add_argument("--source", help="SVG/PNG local path or http(s) URL")
    sp.add_argument("--size", default="176x176")
    sp.add_argument("--threshold", type=int, default=140)
    sp.add_argument("--out", help="also write the PNG locally")
    sp.set_defaults(fn=cmd_pics_add)

    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
