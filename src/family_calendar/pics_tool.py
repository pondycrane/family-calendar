"""By-hand picture rasterizer + store for the family calendar.

The tooling an agent or human uses to produce ONE calendar picture by hand:
takes an SVG or PNG source — a local file, or the URL of a small line drawing
found online (an existing ``./assets/calendar-icons/<key>.svg`` is used
automatically) — renders it **1-bit black & white** at the tile size, and
upserts the resulting PNG bytes into the picture store (``cfg.resolve_database()``)
keyed by the event's ``pic`` string.  Rerunning with the same key overwrites
(idempotent) — regenerating artwork is the primary use.

Prefer a real line drawing found online over an agent-invented SVG: a found
drawing reads much better on the reflective panel.  Rasterizing goes through
:func:`family_calendar.art.rasterize_line_art` — the same trim/fit/center
path the picture sync stage uses, so a portrait source is never squashed.
The configured tile size (``cfg.pictures.tile_w`` / ``tile_h``) is
authoritative; the requested size is used as given.

Usage::

    python3 -m family_calendar.pics_tool --config family-calendar.yaml --key swim
    python3 -m family_calendar.pics_tool --key robodog \\
        --source https://commons.wikimedia.org/wiki/Special:FilePath/Dog.svg
    python3 -m family_calendar.pics_tool --key shopping \\
        --source my-art.svg --size 176x176 --out check.png
    python3 -m family_calendar.pics_tool --list

Host prerequisite for SVG sources: ``pip install cairosvg`` (Pillow is needed
by the rasterizer itself).
"""

from __future__ import annotations

import argparse
import contextlib
import mimetypes
import os
import sys
import tempfile
import urllib.request
from collections.abc import Iterator

from .art import INK_THRESHOLD, rasterize_line_art
from .config import load_config
from .store import open_pic_store

_UA = "family-calendar-pics/1.0"


def _parse_size(size) -> tuple[int, int]:
    """Accept a ``"WxH"`` string or a (w, h) pair; return (width, height)."""
    if isinstance(size, (tuple, list)):
        if len(size) != 2:
            raise ValueError(f"--size must be WxH or (w, h), got {size!r}")
        width, height = int(size[0]), int(size[1])
    else:
        try:
            width_s, height_s = str(size).lower().split("x")
            width, height = int(width_s), int(height_s)
        except (ValueError, AttributeError):
            raise ValueError(f"--size must be WxH, e.g. 176x176, got {size!r}") from None
    if width <= 0 or height <= 0:
        raise ValueError(f"tile size must be positive, got {size!r}")
    return width, height


def load_png_bytes(source_path: str, width: int, height: int,
                   threshold: int) -> bytes:
    """Render a local SVG/PNG file to a 1-bit B&W tile of (width, height).

    ``source_path`` must be a local file (URLs are materialized by
    :func:`materialize_source` before this is called).  An SVG is rasterized
    at 4x the tile width so the trim/contain step in
    :func:`family_calendar.art.rasterize_line_art` has real pixels to work
    with; a raster source is used at its own resolution.  Both keep their
    aspect ratio — a portrait drawing is fitted and centered, never squashed.
    """
    lower = source_path.lower()
    if lower.endswith(".svg"):
        try:
            import cairosvg
        except ImportError as exc:  # pragma: no cover - host tool
            raise RuntimeError(
                "cairosvg is required for SVG sources — "
                "pip install cairosvg"
            ) from exc
        raw = cairosvg.svg2png(
            url=source_path, output_width=width * 4, background_color="white",
        )
        if raw is None:
            raise RuntimeError(f"cairosvg rendered {source_path!r} to nothing")
    else:
        with open(source_path, "rb") as f:
            raw = f.read()

    return rasterize_line_art(raw, width, height, threshold)


def default_source(pic_key: str, anchor: str | None = None) -> str | None:
    """The conventional per-key source: ``assets/calendar-icons/<key>.svg``.

    Resolved against *anchor* (the config file's directory, i.e. the clone)
    rather than the process cwd, so the right clone's assets are found no
    matter where the command runs from.  Read-only input lookup.
    """
    base = anchor or os.getcwd()
    candidate = os.path.join(base, "assets", "calendar-icons", f"{pic_key}.svg")
    return candidate if os.path.isfile(candidate) else None


def _is_url(source: str) -> bool:
    return source.startswith(("http://", "https://"))


def _suffix_for(data: bytes, content_type: str | None) -> str:
    """Pick the loader-driving file suffix from the HTTP content type (with a
    byte sniff fallback) so the right renderer is used regardless of the URL
    shape: ``.svg`` goes to cairosvg, everything else to Pillow."""
    low = (content_type or "").lower()
    if "svg" in low or data[:64].lstrip().startswith((b"<svg", b"<?xml")):
        return ".svg"
    ext = mimetypes.guess_extension(low.split(";")[0].strip())
    return ext if ext else ".png"


@contextlib.contextmanager
def materialize_source(source: str) -> Iterator[str]:
    """Yield a local path loadable by cairosvg/Pillow.

    http(s) URLs are downloaded to a tempfile first (suffix chosen so the
    renderer matches the payload); local paths pass straight through.  The
    fetched line drawing should be small; a bounded timeout keeps the tool
    from hanging on a bad URL.
    """
    if not _is_url(source):
        yield source
        return

    req = urllib.request.Request(
        source,
        headers={"User-Agent": _UA},
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = resp.read()
        ctype = resp.headers.get_content_type()
    with tempfile.NamedTemporaryFile(
        prefix="calendar-pic-", suffix=_suffix_for(data, ctype),
    ) as tf:
        tf.write(data)
        tf.flush()
        yield tf.name


def run_add(cfg, key: str, source: str | None, size, threshold: int,
            out: str | None = None) -> int:
    """Fetch/render one source and put it in the picture store.

    ``size`` is a ``"WxH"`` string or a (width, height) pair; ``source`` may
    be a local path, an http(s) URL, or None to use the conventional
    ``./assets/calendar-icons/<key>.svg``.  When ``out`` is given the tile PNG
    is also written there.  Returns 0 after a successful put; raises on a
    missing source or a failed fetch/render.
    """
    width, height = _parse_size(size)
    source = source or default_source(key, anchor=cfg.anchor_dir())
    if not source:
        raise ValueError(
            f"no source for key {key!r}: pass a source or add "
            f"assets/calendar-icons/{key}.svg under the working directory")

    with materialize_source(source) as local:
        png = load_png_bytes(local, width, height, threshold)
    if _is_url(source):
        print(f"Fetched {source} ({len(png)}-byte tile)")

    if out:
        with open(out, "wb") as f:
            f.write(png)
        print(f"Wrote {len(png)} bytes to {out}")

    store = open_pic_store(cfg.resolve_database())
    try:
        rec = store.put(key, png, width, height)
        print(
            f"Stored {key!r}: {rec['width']}x{rec['height']} "
            f"{rec['mime']} ({len(rec['bytes'])} bytes)"
        )
    finally:
        store.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python3 -m family_calendar.pics_tool",
        description="Rasterize one line drawing into a 1-bit calendar picture tile "
                    "and store it under an event's pic key.",
    )
    parser.add_argument("--config", help="path to family-calendar.yaml "
                                         "(default: --config env FC_CONFIG, ./family-calendar.yaml, "
                                         "~/.config/family-calendar/config.yaml)")
    parser.add_argument("--key", help="CalEvent.pic key to store under (upsert)")
    parser.add_argument("--source", help="SVG or PNG source — local path or http(s) URL; "
                                         "defaults to assets/calendar-icons/<key>.svg under the cwd")
    parser.add_argument("--size", default="176x176",
                        help="tile WxH (defaults to the config's tile size shape); "
                             "default 176x176")
    parser.add_argument("--threshold", type=int, default=INK_THRESHOLD,
                        help=f"B&W threshold 0-255 (default {INK_THRESHOLD})")
    parser.add_argument("--out", help="also write the PNG locally")
    parser.add_argument("--list", action="store_true",
                        help="list stored picture keys and exit")
    args = parser.parse_args(argv)

    try:
        cfg = load_config(args.config)
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    if args.list:
        store = open_pic_store(cfg.resolve_database())
        try:
            for k in store.keys():
                print(k)
        finally:
            store.close()
        return 0
    if not args.key:
        parser.error("--key is required (or --list)")

    try:
        return run_add(cfg, args.key, args.source, args.size, args.threshold,
                       args.out)
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
