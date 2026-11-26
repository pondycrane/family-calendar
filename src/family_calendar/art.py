"""Image math for family-calendar line-art picture tiles.

A calendar picture is a small **1-bit black-and-white** PNG: a web line
drawing / coloring page, trimmed to its subject and fitted,
aspect-preserving, into a tile that renders crisply on a small reflective
LCD panel.  This module is the pure image math both picture paths share —
no storage, no network:

- ink thresholding (:func:`ink_mask`) and 8-connected component analysis
  (:func:`_label`, labelled on a 2x-downscaled BOX copy so thin lines do
  not fragment),
- subject masking (:func:`subject_mask`): drop page furniture (a site
  banner, a page number, a printed frame) and keep only the drawing, its
  enclosed face detail included,
- page-structure measurement (:func:`page_structure`,
  :func:`is_print_sheet_structure`, :func:`is_print_sheet`): reject
  multi-panel sheets and collages, whose characters shrink to specks at
  tile size,
- :func:`rasterize_line_art` — the one rasterizer used by the picture sync
  stage (:mod:`family_calendar.pics`) and the by-hand tool
  (:mod:`family_calendar.pics_tool`) — plus :func:`content_aspect`,
  :func:`has_page_frame` and the pure :func:`quantize_1bit`.

The picture bytes themselves are stored by :mod:`family_calendar.store`;
nothing in this module touches a database.  Pillow is imported lazily and
is optional at import time — the pure helpers work without it and the
imaging paths raise a clear RuntimeError when it is missing.
"""

from __future__ import annotations

from typing import Any

# Contract values for the tile size (see :func:`pick_tile_size`).
SCREEN_W = 300
SCREEN_H = 400
DEFAULT_TILE_W = 176
DEFAULT_TILE_H = 176


def pick_tile_size(screen_w: int = SCREEN_W, screen_h: int = SCREEN_H) -> tuple[int, int]:
    """Return (width, height) for a calendar picture on the panel.

    The picture is a tile inside the event row: it must leave room for the
    title/time/date text.  Defaults to a 176x176 square (the headline slot in
    the panel's 400x300 landscape layout); the smaller of the two dimensions
    governs so the tile never exceeds the panel.  The picture stage reads the
    configured size (``cfg.pictures.tile_w`` / ``cfg.pictures.tile_h``)
    instead of calling this; the function stays as the shape reference.
    """
    return (min(DEFAULT_TILE_W, screen_w - 20), min(DEFAULT_TILE_H, screen_h - 20))


# ---------------------------------------------------------------------------
# Rasterizing a line drawing into the tile
# ---------------------------------------------------------------------------
# The tile is square, the sources are not: a coloring page is typically
# portrait (700x900, 864x1184) and a naive square resize squashes the figure
# into an unrecognizable blob.  These constants drive the shared rasterizer
# used by both the picture sync stage (``pics.py``) and the by-hand tool
# (``pics_tool.py``):
#   - INK_THRESHOLD: generous white so anti-aliased line art keeps its ink;
#   - INK_COVERAGE: a downscaled cell holding at least this much ink stays
#     black, which is what lets a 1-px line survive a 10x downscale;
#   - TILE_MARGIN: white breathing room inside the tile, tile pixels;
#   - MAX_CONTENT_ASPECT: a drawing whose ink bbox is more than this wide or
#     tall (a banner, a row of panels) is a sliver at tile size;
#   - SUBJECT_MIN_BBOX_FRAC: components smaller than this share of the page
#     are furniture, not the drawing (see subject_mask).
INK_THRESHOLD = 140
INK_COVERAGE = 0.09
TILE_MARGIN = 6
MAX_CONTENT_ASPECT = 2.6
# A connected ink component smaller than this fraction of the page area is
# page furniture (a footer logo, a page number, a speck), not the drawing —
# UNLESS it lies inside the drawing's own bbox.  A character's eyes, mouth and
# cheeks are SEPARATE components (enclosed by the head outline, not touching
# it) and are routinely ~0.5-2% of the page, so a bare size cut deleted every
# face; see subject_mask.
SUBJECT_MIN_BBOX_FRAC = 0.04
# An interior component counts as part of the drawing when this much of its
# bbox falls inside the main component's bbox.
SUBJECT_INTERIOR_CONTAIN = 0.9
# ...and when it is compact.  A face feature (eye, mouth, cheek) is roughly
# round; a page rule or a banner strip inside the figure's bbox is not.
SUBJECT_INTERIOR_MIN_ASPECT = 0.2
SUBJECT_INTERIOR_MAX_ASPECT = 5.0
# A page FRAME (a printed border, often carrying "Coloring Pages" text and a
# page number) is the largest ink component and spans the whole page; banner
# text touching it cannot be trimmed by any component rule, so the page is
# cropped to just inside the frame instead.  The trim drops the border line.
PRINT_FRAME_SPAN = 0.9
PRINT_FRAME_TRIM = 0.03
# A character drawn as several unconnected parts (head, body, tail, racket)
# must not count as several characters, so figure-sized components whose
# bboxes come within this fraction of the page are merged into one drawing.
SUBJECT_CLUSTER_GAP = 0.02
# A caption / banner word ("PSYDUCK", "MARSHALL", "CHARMANDER") is a single
# component that is WIDE, SHORT and DENSE — a line of glyphs fills its bbox,
# while line art fills only ~0.05-0.15 of its own.  It sits just above the
# drawing, so the cluster gap would otherwise merge it in and the word landed
# in the tile above the character.  Such a component is never part of the
# drawing.
TEXT_MIN_ASPECT = 2.0
TEXT_MAX_HEIGHT_FRAC = 0.2
TEXT_MIN_DENSITY = 0.12
# A collage / thumbnail sheet packs four or more characters into one cluster
# that spans most of the page, and each shrinks to a speck at 176 px.  One
# character in parts is 1-3 components, so this bound is well clear of it.
PRINT_SHEET_MAX_FIGURES = 4
PRINT_SHEET_SPAN = 0.75
# A page that scatters several characters around keeps only a fraction of its
# figure-sized ink in the drawing cluster; a single drawing keeps ~all of it.
# Measured on real sources: one drawing >= 0.91, a scattered grid 0.38.
PRINT_SHEET_MIN_SHARE = 0.6
# Figure connectivity is resolution-dependent: in a stack of characters that
# touch along a hairline, a low-res copy of the page merges them into 1-2 ink
# components and slips past the sheet rule, while the same art at full size
# splits into four (measured: 736 px -> 2, 1472 px -> 3, 1600 px -> 4; single
# characters stay at 1 at every size).  The structure is therefore measured
# at a floor of this many pixels on the long side, so every copy of a page —
# the originals URL and its thumbnail mirror — yields the same verdict.
STRUCTURE_MIN_LONG_SIDE = 1600


def ink_mask(img: Any, threshold: int = INK_THRESHOLD) -> Any:
    """Threshold a Pillow image to an ink mask (255 = ink, 0 = white)."""
    return img.convert("L").point(lambda v: 255 if v < threshold else 0)


def _require_pillow():
    try:
        from PIL import Image  # noqa: PLC0415
    except ImportError as exc:  # pragma: no cover - host tooling has Pillow
        raise RuntimeError(
            "Pillow is required to rasterize a calendar picture — "
            "pip install Pillow"
        ) from exc
    return Image


def _label(mask):
    """8-connected ink components of a mask, labeled on a 2x-downscaled copy.

    BOX downscaling keeps a 1-px line above the cut, so thin line work does
    not fragment.  Returns ``(comps, sw, sh)``; each comp is ``((x1, y1, x2,
    y2), cells)`` in the downscaled grid, ``cells`` being its cell indices.
    """
    from collections import deque  # noqa: PLC0415

    pil = _require_pillow()
    w, h = mask.size
    down = 2
    sm = mask.resize((max(1, w // down), max(1, h // down)),
                     pil.Resampling.BOX).point(lambda v: 255 if v >= 64 else 0)
    sw, sh = sm.size
    px = sm.load()
    seen = bytearray(sw * sh)
    comps = []
    for i in range(sw * sh):
        if seen[i] or px[i % sw, i // sw] == 0:
            continue
        queue = deque([i])
        seen[i] = 1
        cells = []
        x1 = y1 = sw + sh
        x2 = y2 = -1
        while queue:
            j = queue.popleft()
            cells.append(j)
            x, y = j % sw, j // sw
            x1, y1, x2, y2 = min(x1, x), min(y1, y), max(x2, x), max(y2, y)
            for nx, ny in ((x - 1, y), (x + 1, y), (x, y - 1), (x, y + 1),
                           (x - 1, y - 1), (x + 1, y + 1), (x - 1, y + 1), (x + 1, y - 1)):
                if 0 <= nx < sw and 0 <= ny < sh:
                    k = ny * sw + nx
                    if not seen[k] and px[nx, ny]:
                        seen[k] = 1
                        queue.append(k)
        comps.append(((x1, y1, x2, y2), cells))
    return comps, sw, sh


def _page_mask_from_image(im, threshold: int = INK_THRESHOLD):
    """Ink mask of a decoded page, cropped inside a printed page FRAME.

    Returns ``(mask, crop_box_or_None)``, the box in the image's pixels.
    """
    full = ink_mask(im, threshold)
    comps, sw, sh = _label(full)
    if not comps:
        return full, None
    x1, y1, x2, y2 = max(
        (c[0] for c in comps),
        key=lambda b: (b[2] - b[0] + 1) * (b[3] - b[1] + 1))
    if not ((x2 - x1 + 1) / sw >= PRINT_FRAME_SPAN
            and (y2 - y1 + 1) / sh >= PRINT_FRAME_SPAN):
        return full, None
    fx1, fy1, fx2, fy2 = x1 * 2, y1 * 2, x2 * 2 + 1, y2 * 2 + 1
    trim = max(2, int(PRINT_FRAME_TRIM * min(fx2 - fx1, fy2 - fy1)))
    box = (fx1 + trim, fy1 + trim, fx2 - trim, fy2 - trim)
    if box[2] <= box[0] or box[3] <= box[1]:
        return full, None
    return full.crop(box), box


def _page_mask(raw: bytes, threshold: int = INK_THRESHOLD):
    """Ink mask of a source page, cropped inside a printed page FRAME.

    Coloring-page sites wrap the drawing in a border that carries their
    "Coloring Pages" banner and a page number.  That banner text touches the
    border, so no component rule can drop it, and it landed in the tile as a
    black smear above the drawing.  The border is the page's largest ink
    component and spans both dimensions; when one is found the mask is
    cropped to just inside it, and a small trim removes the border line
    itself so it cannot ride into the tile.

    Returns ``(mask, crop_box_or_None)``, the box in source pixels.
    """
    import io  # noqa: PLC0415

    pil = _require_pillow()
    with pil.open(io.BytesIO(raw)) as im:
        return _page_mask_from_image(im, threshold)


def has_page_frame(raw: bytes, threshold: int = INK_THRESHOLD) -> bool:
    """True when the page is wrapped in a printed banner-bearing border."""
    return _page_mask(raw, threshold)[1] is not None


def _is_text_like(bbox, cells, sw: int, sh: int) -> bool:
    """True when a component is a word of text, not line work.

    A caption fills its bbox (glyph strokes cover most of the cell area),
    is much wider than tall, and is only a shallow band of the page.  A
    drawing's outline fills far less of its own bbox and is roughly as tall
    as it is wide.
    """
    x1, y1, x2, y2 = bbox
    bw, bh = x2 - x1 + 1, y2 - y1 + 1
    if bh > TEXT_MAX_HEIGHT_FRAC * sh:
        return False
    if bw / bh < TEXT_MIN_ASPECT:
        return False
    return len(cells) / max(1, bw * bh) >= TEXT_MIN_DENSITY


def _drawing_cluster(comps, sw: int, sh: int):
    """The drawing's own components: the largest FIGURE plus its neighbours.

    A character is often drawn as several touching-but-unconnected parts (a
    head outline, the body, a tail, a tennis racket), each of which is a
    figure-sized component.  Counting them as separate figures would reject a
    perfectly good single-character drawing, so components whose bboxes are
    within ``SUBJECT_CLUSTER_GAP`` of each other are merged and the biggest
    cluster is the drawing.

    Returns ``(cluster_cells, cluster_bbox, n_figures)`` — ``n_figures`` is
    how many figure-sized components the cluster holds, which is what tells a
    collage (several characters packed together) from one character in parts.
    """
    area = max(1, sw * sh)
    min_area = SUBJECT_MIN_BBOX_FRAC * area
    figs = [c for c in comps
            if (c[0][2] - c[0][0] + 1) * (c[0][3] - c[0][1] + 1) >= min_area
            and not _is_text_like(c[0], c[1], sw, sh)]
    if not figs:
        return [], None, 0
    gx = int(sw * SUBJECT_CLUSTER_GAP)
    gy = int(sh * SUBJECT_CLUSTER_GAP)
    seed = max(figs, key=lambda c: (c[0][2] - c[0][0] + 1) * (c[0][3] - c[0][1] + 1))
    cluster = [seed]
    box = list(seed[0])
    grew = True
    while grew:
        grew = False
        for comp in figs:
            if any(comp[0] == c[0] for c in cluster):
                continue
            b = comp[0]
            if (b[0] - gx <= box[2] and box[0] - gx <= b[2]
                    and b[1] - gy <= box[3] and box[1] - gy <= b[3]):
                cluster.append(comp)
                box = [min(box[0], b[0]), min(box[1], b[1]),
                       max(box[2], b[2]), max(box[3], b[3])]
                grew = True
    return cluster, tuple(box), len(cluster)


def page_structure(raw: bytes, threshold: int = INK_THRESHOLD):
    """Structure of a source page: (cluster_span, n_figures, figure_area_share).

    Measured with any printed frame cropped away (see :func:`_page_mask`),
    because the frame is not the drawing.

    - ``cluster_span``: the drawing cluster's bbox as a fraction of the page.
    - ``n_figures``: figure-sized components inside that cluster.
    - ``figure_area_share``: what fraction of the page's figure-sized ink the
      cluster holds.  A single drawing keeps ~all of it; a page that scatters
      several separate characters around (a thumbnail grid) keeps only its
      biggest one.

    Measured at a floor of :data:`STRUCTURE_MIN_LONG_SIDE` pixels on the long
    side (a smaller source is upscaled first): a stack of characters that
    touch along a hairline merges into fewer components in a low-res copy of
    the page and would otherwise pass the sheet rule, while the same art at
    full size splits into four.
    """
    import io  # noqa: PLC0415

    pil = _require_pillow()
    with pil.open(io.BytesIO(raw)) as im:
        im = im.convert("L")
        w, h = im.size
        if max(w, h) < STRUCTURE_MIN_LONG_SIDE:
            scale = STRUCTURE_MIN_LONG_SIDE / max(w, h)
            im = im.resize(
                (max(1, round(w * scale)), max(1, round(h * scale))),
                pil.Resampling.LANCZOS)
        mask, _ = _page_mask_from_image(im, threshold)
    comps, sw, sh = _label(mask)
    area = max(1, sw * sh)
    cluster, box, n_figures = _drawing_cluster(comps, sw, sh)
    if box is None:
        return 0.0, 0, 0.0
    span = ((box[2] - box[0] + 1) * (box[3] - box[1] + 1)) / area
    min_area = SUBJECT_MIN_BBOX_FRAC * area
    figs = [c for c in comps
            if (c[0][2] - c[0][0] + 1) * (c[0][3] - c[0][1] + 1) >= min_area
            and not _is_text_like(c[0], c[1], sw, sh)]
    total = sum((c[0][2] - c[0][0] + 1) * (c[0][3] - c[0][1] + 1) for c in figs)
    held = sum((c[0][2] - c[0][0] + 1) * (c[0][3] - c[0][1] + 1) for c in cluster)
    return span, n_figures, held / max(1, total)


def is_print_sheet_structure(span: float, n_figures: int,
                             share: float) -> bool:
    """The print-sheet rule applied to an already-measured page structure.

    Split out so a caller that needs ``n_figures`` anyway (the solo-character
    gate) measures the page once instead of decoding it twice.
    """
    return ((n_figures >= PRINT_SHEET_MAX_FIGURES and span >= PRINT_SHEET_SPAN)
            or share < PRINT_SHEET_MIN_SHARE)


def is_print_sheet(raw: bytes, threshold: int = INK_THRESHOLD) -> bool:
    """True when the source is a multi-panel sheet / collage, not one drawing.

    Two measured shapes, both of which shrink every character to a speck at
    176 px: several characters packed into one cluster spanning most of the
    page (a thumbnail grid), or several separate characters scattered around
    it (a collage), of which only the biggest would be kept.
    """
    span, n_figures, share = page_structure(raw, threshold)
    return is_print_sheet_structure(span, n_figures, share)


def subject_mask(raw: bytes, threshold: int = INK_THRESHOLD,
                 min_bbox_frac: float = SUBJECT_MIN_BBOX_FRAC,
                 interior_contain: float = SUBJECT_INTERIOR_CONTAIN):
    """Ink mask of the DRAWING only: (mask, bbox), page furniture removed.

    A plain ink bbox keeps whatever else the page carries — a site footer
    logo, a page number, stray specks — and those land in the tile as black
    blobs beside the figure.  So the ink is labelled into connected components
    on a 2x-downscaled mask (BOX keeps a 1-px line above the cut), and a
    component is kept when either:

    - it is a figure-sized part of the drawing's cluster (see
      :func:`_drawing_cluster`) — the head outline, the body, a tail; or
    - it lies INSIDE the largest kept component's bbox (>= ``interior_contain``
      of its own bbox area) and is compact — the face.  A character's eyes,
      mouth and cheeks are enclosed by the head outline rather than touching
      it, so they are separate components of ~0.5-2% of the page; a size cut
      alone deleted every face and left blank heads on the panel.  The
      compactness bound keeps a wide strip (a page rule or a banner that
      happens to sit inside the figure's bbox) out.

    A printed page FRAME is cropped away first (:func:`_page_mask`), so its
    banner and page number never reach the component rules at all.

    The kept mask is scaled back and intersected with the full-resolution ink
    so line weight is unchanged.

    Returns ``(mask_image, (x1, y1, x2, y2))`` in source pixels; ``(None,
    None)`` when the source has no drawing (no component reaches the size
    cut — a bare page rule is not artwork).
    """
    from PIL import ImageChops  # noqa: PLC0415

    pil = _require_pillow()
    full, _crop = _page_mask(raw, threshold)
    w, h = full.size
    comps, sw, sh = _label(full)
    cluster, box, _n = _drawing_cluster(comps, sw, sh)
    if box is None:
        return None, None
    mx1, my1, mx2, my2 = box
    min_area = min_bbox_frac * sw * sh
    keep = bytearray(sw * sh)
    for bbox, cells in comps:
        x1, y1, x2, y2 = bbox
        bw, bh = x2 - x1 + 1, y2 - y1 + 1
        if bw * bh >= min_area and _is_text_like(bbox, cells, sw, sh):
            # A caption WORD is a figure-sized, dense, wide-short band; a
            # mouth is wide and short too, but far below the size cut, so
            # this only ever drops captions — never face detail.
            continue
        if any(bbox == c[0] for c in cluster):
            for j in cells:
                keep[j] = 1
            continue
        ix1, iy1 = max(x1, mx1), max(y1, my1)
        ix2, iy2 = min(x2, mx2), min(y2, my2)
        if ix2 < ix1 or iy2 < iy1:
            continue
        inside = (ix2 - ix1 + 1) * (iy2 - iy1 + 1)
        if inside / max(1, bw * bh) < interior_contain:
            continue
        if len(cells) < 4:  # a speck inside the drawing is noise, not detail
            continue
        if not (SUBJECT_INTERIOR_MIN_ASPECT <= bw / bh
                <= SUBJECT_INTERIOR_MAX_ASPECT):
            continue  # a wide strip is a rule/banner, not a face feature
        for j in cells:
            keep[j] = 1
    kept = pil.frombytes("L", (sw, sh), bytes(255 if k else 0 for k in keep))
    up = kept.resize((w, h), pil.Resampling.NEAREST)
    mask = ImageChops.logical_and(up.convert("1"), full.convert("1"))
    mask = mask.convert("L").point(lambda v: 255 if v else 0)
    bbox = mask.getbbox()
    if bbox is None:
        return None, None
    return mask, bbox


def content_aspect(raw: bytes, threshold: int = INK_THRESHOLD) -> float | None:
    """Width/height of the source's subject bbox, or None when it has none.

    Used to reject strip-shaped hits (a banner or a multi-panel print sheet)
    before they are shrunk to a speck.
    """
    _, bbox = subject_mask(raw, threshold)
    if bbox is None:
        return None
    return (bbox[2] - bbox[0]) / max(1, bbox[3] - bbox[1])


def rasterize_line_art(raw: bytes, width: int = DEFAULT_TILE_W,
                       height: int = DEFAULT_TILE_H,
                       threshold: int = INK_THRESHOLD,
                       margin: int = TILE_MARGIN) -> bytes:
    """Render a line drawing to a 1-bit PNG tile, aspect-preserving.

    1. crop away a printed page frame, then trim to the SUBJECT bbox
       (:func:`subject_mask`): the page's white border, a footer bar or a
       page number would otherwise ride along and land in the tile as a
       black blob beside the drawing;
    2. threshold at full resolution and area-average the ink mask down (BOX =
       mean ink coverage per cell), marking a cell black only when it holds a
       real amount of ink — thin 1-px lines survive, photo noise does not;
    3. scale by the smaller of the two fits and CENTER the result on a white
       tile, so the drawing keeps its own proportions.

    Returns the 1-bit PNG bytes (a blank tile when the source has no ink).
    """
    import io  # noqa: PLC0415

    pil = _require_pillow()
    mask, bbox = subject_mask(raw, threshold)
    buf = io.BytesIO()
    if mask is None or bbox is None:
        pil.new("1", (width, height), 1).save(buf, format="PNG", bits=1)
        return buf.getvalue()
    mask = mask.crop(bbox)
    cw, ch = mask.size
    fit = min((width - 2 * margin) / cw, (height - 2 * margin) / ch)
    nw = max(1, int(cw * fit))
    nh = max(1, int(ch * fit))
    small = mask.resize((nw, nh), pil.Resampling.BOX)
    coverage_cut = INK_COVERAGE * 255
    tile = small.point(
        lambda v: 0 if v >= coverage_cut else 255, mode="1")  # type: ignore[operator]
    out = pil.new("1", (width, height), 1)
    out.paste(tile, ((width - nw) // 2, (height - nh) // 2))
    out.save(buf, format="PNG", bits=1, optimize=True)
    return buf.getvalue()


def quantize_1bit(values: list[list[int]], threshold: int = 128) -> list[list[int]]:
    """Threshold a grayscale grid (0-255) to 1-bit black/white (0/255).

    Pure function (no imaging libraries) so the pixel fallback stays testable;
    the PNG pipeline in ``pics_tool.py`` uses the same threshold.
    Values >= threshold become white (255) — ink-free background; values below
    become black (0) — the line work.
    """
    return [
        [255 if v >= threshold else 0 for v in row]
        for row in values
    ]
