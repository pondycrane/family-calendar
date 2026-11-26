"""Activity picture stage for the family calendar: web line art -> 1-bit tile.

For each *upcoming* kid event (``participants`` non-empty) whose ``pic`` key
is not yet in the picture store, this stage:

1. reads the event's ACTIVITY out of its title ("J tennis 4pm" -> playing
   tennis, "W dental" -> at the dentist) from the built-in
   :data:`DEFAULT_ACTIONS` map, extended/overridden by
   ``cfg.pictures.activities``,
2. searches the internet for a line drawing / coloring page of a cartoon
   character the kid follows — one of the matching ``Kid.characters`` — doing
   that activity (Wikimedia Commons, plus DuckDuckGo's keyless image index),
3. trims the hit to its ink and fits it, aspect-preserving, into a 1-bit
   black-and-white ``cfg.pictures.tile_w`` x ``cfg.pictures.tile_h`` tile,
4. stores it under the event's ``pic`` key.

There is NO image generation model anywhere in this path, and no model call
of any kind: the queries are deterministic, the framing is a Pillow ink-bbox
trim plus a contain fit, and the quality gate is a pixel measurement.  A
subject with no acceptable online line drawing stays artless and is retried
on the next run (or stored by hand with
``python -m family_calendar.pics_tool --key <key> --source <url>``).

Why characters: the panel is for the kids, so the tile shows a character
they recognize from the shows they follow.  The CHARACTER comes first: the
web has no "<character> <activity>" line art for most activities, so a themed
event shows the character doing the activity when such a page exists and the
character standing about otherwise, rather than dropping to an anonymous kid
at the activity.  The activity only decides inside the character class (a
character mid-activity beats one standing about), and a drawing another
event already shows ranks below both (a distinct themed drawing beats a
repeat, a repeat still beats a generic kid).  When no character drawing
exists online, the queries fall back to a generic kid doing the activity, so
an event is never left artless for lack of a licensed character page.

Everything family-specific is configuration, not code: per-kid character
pools (``Kid.characters``), the fallback noun (``Kid.word``), per-kid action
pins (``cfg.pictures.action_pins``), better search phrasings for weak
subjects (``cfg.pictures.character_search``) and the rival-cast gate
(``cfg.pictures.character_rivals``).  The shipped defaults are generic —
the built-in activity map and a small pool of widely-drawn cartoon
characters for events with no tracked kid.

Idempotent: a ``pic`` key already present in the store is skipped, so
re-runs only do new events (``force=True`` regenerates).

Usage (library entry point)::

    from family_calendar.pics import run_pics
    run_pics(cfg)                          # fill missing tiles
    run_pics(cfg, force=True, since_days=14)   # backfill recent tiles
"""

from __future__ import annotations

import hashlib
import io
import json
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from .art import (  # noqa: E402
    MAX_CONTENT_ASPECT,
    TILE_MARGIN,
    _require_pillow,
    content_aspect,
    is_print_sheet_structure,
    page_structure,
    rasterize_line_art,
)
from .store import open_stores  # noqa: E402

_UA = "family-calendar-pics/1.0 (family calendar)"


def _prefer_ipv4() -> None:
    import socket as _s

    orig = _s.getaddrinfo
    _s.getaddrinfo = lambda h, p, *a, **k: sorted(
        orig(h, p, *a, **k), key=lambda r: r[0] != _s.AF_INET
    )


# ---------------------------------------------------------------------------
# Event title -> activity phrase (usable as "<character> <action> coloring page")
# ---------------------------------------------------------------------------
# Longest key first so "ice skating" is matched before "skat", and "ninja
# warrior" before "warrior".  The phrase is what the search query and the
# picture show; an event with no known activity falls back to a generic kid.
# Site-specific entries (school names) belong in the config's
# ``pictures.activities``, which extends/overrides this built-in dict.
DEFAULT_ACTIONS: dict[str, str] = {
    "ninja": "doing martial arts",
    "martial arts": "doing martial arts",
    "ice skating": "ice skating",
    "field trip": "on a field trip",
    "grandparents": "visiting grandparents",
    "grocery": "at the grocery store",
    "playdate": "playing with a friend",
    "birthday": "at a birthday party",
    "basketball": "playing basketball",
    "swimming": "swimming",
    "swim": "swimming",
    "tennis": "playing tennis",
    "soccer": "playing soccer",
    "chess": "playing chess",
    "dentist": "at the dentist",
    "dental": "at the dentist",
    "doctor": "at the doctor",
    "piano": "playing piano",
    "dance": "dancing",
    "karate": "doing karate",
    "hockey": "playing hockey",
    "surf": "surfing",
    "golf": "playing golf",
    "movie": "watching a movie",
    "park": "at the park",
    "travel": "traveling",
    "church": "at church",
    "easter": "hunting easter eggs",
    "xmas": "at christmas",
    "christmas": "at christmas",
    "test": "taking a test",
    "school": "at school",
    # A class event's activity is a kid AT A DESK, not a place: "in class" is
    # not a searchable phrase ("kids in class coloring page" returns
    # classroom mockups and print sheets), while "studying" is the activity
    # the panel illustrates.
    "class": "studying",
    "chinese": "studying",
    "conference": "at school",
    "assessment": "at school",
    "dismissal": "at school",
    "pick up": "at school",
    "party": "at a party",
    # Generic activities that commonly appear on family calendars and would
    # otherwise fall back to a standing character.
    "magic": "doing magic",
    "walk": "walking",
}
DEFAULT_ACTION = ""


def _participant_names(participants: list[str] | tuple[str, ...]) -> set[str]:
    """Lowercased, stripped participant tokens (emails/names as given)."""
    return {n.strip().lower() for n in participants if n and n.strip()}


def _kid_for(name: str, cfg):
    """The configured :class:`Kid` a participant token refers to, or None.

    Matches the kid's name or one of its aliases (``Kid.name_tokens``).
    """
    if not name:
        return None
    direct = cfg.kid(name)
    if direct is not None:
        return direct
    for kid in cfg.kids:
        if name in kid.name_tokens():
            return kid
    return None


def extract_action(title: str, cfg) -> str:
    """The event's activity phrase, or "" when the title names none.

    Looks through :data:`DEFAULT_ACTIONS` merged with
    ``cfg.pictures.activities`` (config entries win).
    """
    actions = dict(DEFAULT_ACTIONS)
    actions.update(cfg.pictures.activities or {})
    low = title.lower()
    for key in sorted(actions, key=len, reverse=True):
        if key in low:
            return actions[key]
    return DEFAULT_ACTION


def person_word(participants: list[str] | tuple[str, ...], cfg) -> str:
    """The fallback noun when no character drawing is available.

    A single participant is rendered as that kid's own kind (the matching
    ``Kid.word`` — girl, boy, ...); a shared event shows kids together.
    Unknown names stay neutral ("kid").  This is only the LAST query: the
    primary one asks for a cartoon character the kid follows.
    """
    names = _participant_names(participants)
    if len(names) > 1:
        return "kids"
    kid = _kid_for(next(iter(names), ""), cfg)
    return (kid.word if kid else "") or "kid"


def character_pool(participants: list[str] | tuple[str, ...], cfg) -> list[str]:
    """The characters this event may draw: the matching kids' own configured
    characters (union, config order), or the generic pool for events with no
    tracked kid."""
    names = _participant_names(participants)
    pool: list[str] = []
    seen: set[str] = set()
    for name in sorted(names):
        kid = _kid_for(name, cfg)
        if kid is None:
            continue
        for c in kid.characters:
            c = str(c).strip()
            if c and c not in seen:
                seen.add(c)
                pool.append(c)
    return pool or list(cfg.pictures.generic_characters)


def pinned_character(participants: list[str] | tuple[str, ...],
                     action: str, cfg) -> str:
    """The character this event is pinned to, or "" for the normal rotation.

    Reads ``cfg.pictures.action_pins`` (kid name -> {action phrase ->
    character}).  Deterministic and kid-scoped: a shared event takes the
    first pinning kid in sorted order, so the pick never depends on
    participant order.
    """
    if not action:
        return ""
    pins = cfg.pictures.action_pins or {}
    for name in sorted(_participant_names(participants)):
        pinned = pins.get(name, {}).get(action)
        if not pinned:
            kid = _kid_for(name, cfg)
            if kid is not None:
                pinned = pins.get(kid.name.lower(), {}).get(action)
        if pinned:
            return pinned
    return ""


def pick_character(participants: list[str] | tuple[str, ...],
                   title: str, cfg, uid: str = "") -> str:
    """A character from the event's pool, seeded by the event itself.

    The seed includes the event's ``uid``: a recurring series ("J tennis 4pm
    Mon" every week) shares one title, so seeding on the title alone gave every
    occurrence the same character, the same query and therefore the SAME
    drawing — five tennis events all showed one picture.  The uid carries the
    occurrence date, so each event of a series rotates independently.

    Still deterministic (same uid -> same character), so a re-run never
    reshuffles the panel; ``uid`` is optional for callers that only need the
    title-seeded pick (dry runs over ad-hoc titles, tests).
    """
    pool = character_pool(participants, cfg)
    names = sorted(_participant_names(participants))
    key = title + "|" + ",".join(names) + ("|" + uid if uid else "")
    seed = hashlib.sha1(key.encode()).hexdigest()
    return random.Random(seed).choice(pool)


def character_token(character: str) -> str:
    """The distinctive word the ranker looks for in a candidate's title.

    The longest word of the subject: "pikachu" -> pikachu, "paw patrol
    marshall" -> marshall, "peppa pig" -> peppa.  That is the part of the title
    a character drawing always carries.
    """
    words = [w for w in (_norm_title(x) for x in character.split()) if len(w) >= 4]
    return max(words, key=len) if words else ""


# The verb/preposition words in an action phrase ("playing chess" -> chess,
# "at the dentist" -> dentist).  A tile must show the ACTIVITY, so the primary
# query's hit has to name it; these words carry no subject of their own.
_ACTION_STOPWORDS = frozenset({
    "playing", "doing", "at", "in", "on", "the", "a", "an", "with", "and",
    "to", "for", "of", "visiting", "taking", "hunting", "watching", "traveling",
    "going", "class",
})


def action_token(action: str) -> str:
    """The distinctive word of an activity phrase, or "" when there is none.

    "playing chess" -> ``chess``; "at the dentist" -> ``dentist``;
    "studying" -> ``studying``; "doing martial arts" -> ``martial``.  The
    primary search query is ``<character> <action> coloring page``, and
    without this token a hit that merely names the character ("22 Jigglypuff
    Coloring Pages") counts as a match — which is how a standing character,
    doing nothing, reached the panel.
    """
    words = [_norm_title(w) for w in (action or "").split()]
    words = [w for w in words if len(w) >= 4]
    nouns = [w for w in words if w not in _ACTION_STOPWORDS]
    if nouns:
        return max(nouns, key=len)
    return max(words, key=len) if words else ""


def candidate_key(clean: float, names_action: bool,
                  names_subject: bool, distinct: bool = True) -> tuple:
    """Ranking key for one candidate tile, best last-comparable first.

    Order: legible, then names the event's THEMED CHARACTER, then draws the
    event's ACTIVITY, then a drawing no other event already shows, then raw
    legibility.

    The character leads because the panel is for the kids: a recognisable
    animal from the shows they follow is what they came for, and the web has
    no "<character> <activity>" line art for most activities ("Moana playing
    chess" returns sheets and scenes), so activity-first ranking left every
    themed event with an anonymous kid instead.  Within the character class
    the ACTIVITY decides, so a character drawing the event's activity wins
    outright over the same character standing about; an event whose title
    names no activity leaves ``names_action`` False everywhere and legibility
    decides.

    ``distinct`` (False = another event already shows this exact drawing)
    ranks AFTER the character and activity, so a series reuses one themed
    drawing rather than falling back to an anonymous kid, but still prefers a
    different themed drawing when the web has one.

    "Character first" cannot put the wrong animal on the panel: a page naming
    a rival cast member is rejected before scoring (:func:`rival_in_title`),
    and a character page that does not draw the activity must show ONE figure
    (:func:`solo_figure_ok`) -- the Pua-beside-Heihei sheet that started the
    activity-first rule fails both gates now.
    """
    return (clean >= CLEAN_MIN_LEGIBLE, names_subject, names_action,
            distinct, clean)


def is_ideal_tile(key: tuple) -> bool:
    """True when *key* is the tile the stage wants most: a legible, DISTINCT
    drawing of the event's themed character DOING the event's activity.

    Only that stops the query loop early; a legible character that is merely
    standing there, or a drawing another event already shows, keeps the loop
    alive -- a later query can still return the same character mid-activity.
    """
    return bool(key[0] and key[1] and key[2] and key[3])


def solo_figure_ok(names_action: bool, n_figures: int) -> bool:
    """May a page with *n_figures* figure-sized blobs become this event's tile?

    A page that does NOT draw the event's activity is a standing character
    (or a cast sheet), and two blobs there means the kid sees the wrong
    animal -- the "Maui & Heihei" sheet that put a second creature beside the
    featured one for a martial-arts class.

    A page that NAMES the activity may carry a second blob: a racket, a
    ball, a chessboard, an opponent.  Requiring one blob there rejected
    "Free Girl Playing Tennis coloring worksheet" (girl + racket) and fell
    back to a standing figure for "J tennis 3:30" -- the activity is what
    the panel illustrates, so the extra blob is allowed.
    """
    return n_figures <= 1 or names_action


def _rivals_for(character: str, cfg) -> frozenset[str]:
    """Rival cast members for *character* from ``cfg.pictures.character_rivals``,
    normalized to a frozenset of lowercase strings."""
    raw = (cfg.pictures.character_rivals or {}).get(character)
    if not raw:
        return frozenset()
    return frozenset(str(r).strip().lower() for r in raw if str(r).strip())


def rival_in_title(character: str, title: str, cfg) -> str:
    """A rival cast member named by the candidate's title, or "".

    The title is the only per-candidate text signal; the pixels cannot say
    which animal it is, so a page advertising another character of the same
    show is rejected before its art is considered.
    """
    rivals = _rivals_for(character, cfg)
    if not rivals:
        return ""
    title_n = _norm_title(title)
    for rival in sorted(rivals):
        if rival in title_n:
            return rival
    return ""


def build_queries(title: str, participants: list[str] | tuple[str, ...],
                  cfg, uid: str = "") -> dict:
    """Pick the event's character, activity and web search queries.

    Deterministic: no model decides anything.  ``queries[0]`` is the character
    DOING the activity ("pikachu playing tennis coloring page"); the rest fall
    back to the character alone and then to a generic kid doing the activity,
    so a missing licensed character page still leaves the event illustrated.

    ``uid`` seeds the character per EVENT OCCURRENCE (see ``pick_character``),
    so a recurring series does not show one drawing five times.

    A **pinned** character changes the first query: the event belongs to that
    character in the kid's head, and the character's own art is what must
    reach the panel, so the primary query drops the activity (the web rarely
    has "<character> <activity>" line art — asking for it can return a
    cast-mate's sheet that merely mentions the character).  ``action_token``
    is still reported so a hit that does draw the action can win the
    tiebreak.
    """
    action = extract_action(title, cfg)
    person = person_word(participants, cfg)
    pinned = pinned_character(participants, action, cfg)
    character = pinned or pick_character(participants, title, cfg, uid)
    search = (cfg.pictures.character_search or {}).get(character, character)
    if pinned:
        queries = [f"{search} coloring page",
                   f"{character} coloring page"]
        if action:
            queries.append(f"{person} {action} coloring page")
        else:
            queries.append(f"{person} cartoon coloring page")
    elif action:
        queries = [
            f"{character} {action} coloring page",
            f"{character} coloring page",
            f"{person} {action} coloring page",
        ]
    else:
        queries = [
            f"{character} coloring page",
            f"{person} cartoon coloring page",
            "happy kid cartoon line drawing",
        ]
    return {"action": action, "person": person, "character": character,
            "subject": character_token(character),
            "action_token": action_token(action),
            "queries": _dedupe(queries)}


def _dedupe(items: list[str]) -> list[str]:
    seen, out = set(), []
    for item in items:
        key = _norm_title(item)
        if key and key not in seen:
            seen.add(key)
            out.append(item)
    return out


# ---------------------------------------------------------------------------
# Image sources
# ---------------------------------------------------------------------------

def _get_json(url: str, tries: int = 4) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": _UA})
    for attempt in range(tries):
        try:
            with urllib.request.urlopen(req, timeout=25) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as e:
            if e.code == 429:
                time.sleep(3 * (attempt + 1))
                continue
            raise
    raise RuntimeError("image search rate-limited")


def search_commons(query: str, limit: int = 12):
    url = "https://commons.wikimedia.org/w/api.php?" + urllib.parse.urlencode(
        {
            "action": "query", "generator": "search",
            "gsrsearch": query, "gsrnamespace": 6, "gsrlimit": limit,
            "prop": "imageinfo", "iiprop": "url|mime|size", "format": "json",
        }
    )
    data = _get_json(url)
    out = []
    for p in (data.get("query", {}).get("pages", {}) or {}).values():
        ii = (p.get("imageinfo") or [{}])[0]
        if ii.get("mime", "") not in ("image/jpeg", "image/png", "image/gif"):
            continue
        out.append((p.get("title", ""), ii.get("url", ""),
                    ii.get("width", 0), ii.get("height", 0)))
    return out


# No local image generator is used or reachable from this path: tiles are
# fetched line drawings.  DuckDuckGo's image JSON API is keyless and returns
# coloring pages / line art for the kid-activity queries.
_DDG_IMAGES = "https://duckduckgo.com/i.js"
_DDG_HOME = "https://duckduckgo.com/"
_VQD_CACHE: dict[str, str] = {}
# Title/URL signals that a candidate is line art (coloring book, clipart,
# sketch) vs. a photograph.  Used by the ranker and the ink gate.
_LINE_ART_TITLE_HINTS = (
    "coloring", "colouring", "lineart", "line art", "line-art", "line drawing",
    "line-drawing", "sketch", "clipart", "clip art", "outline", "vector",
)
_PHOTO_TITLE_HINTS = ("photo", "photograph", "real life", "stock photo")
# Generated art is NOT a source: the tile must be a drawing someone drew.
# Two ways a hit announces itself, and BOTH must be caught — the substring
# table alone let "… | BestColoringPages AI" and "… on Craiyon" through, and
# those tiles reached the panel.
_GENERATED_TITLE_HINTS = (
    "ai-generated", "ai generated", "generated vector", "generated image",
    "generative", "midjourney", "stable diffusion", "dall-e", "dalle",
)
# AI image generators / AI art sites, matched against the URL host and the
# title (Craiyon puts its name in the title, not the URL path).
_GENERATED_HOSTS = (
    "craiyon", "nightcafe", "leonardo.ai", "ideogram", "getimg",
    "piclumen", "hotpot.ai", "perchance", "bing image creator",
    "bestcoloringpages ai", "ai-coloring", "aicoloring", "ai coloring",
    "freepik ai", "canva ai", "picsart ai", "openart",
)
# A bare "AI" token: word-boundary matched so "paint"/"chair"/"trail" stay.
_AI_TOKEN = re.compile(r"(?<![a-z0-9])ai(?![a-z0-9])")
# Multi-panel / print-page signals: a sheet of many drawings shrinks every
# figure to an unreadable speck at tile size, so it ranks last.
_MULTI_PANEL_HINTS = (
    "pages", "gallery", "collection", "bundle", "pack", "printable", "pdf",
    "book", "set of", "vol.",
)
# A numbered gallery ("22 Jigglypuff Coloring Pages", "40 Charmander Coloring
# Pages For Kids") is a list page: its hero image is a thumbnail of one of
# dozens, often framed with the site's banner and page decorations.
_GALLERY_LEAD = re.compile(r"^\s*\d+\b")
# The drawing must show a kid, not an object or an adult.
_KID_TITLE_HINTS = ("kid", "kids", "child", "children", "boy", "girl", "cartoon")


def _ddg_vqd(query: str) -> str:
    """Fetch the DuckDuckGo ``vqd`` token required by the image API.

    Cached per query: one run searches many events, and the token is
    valid for the session, so re-fetching it per call only burns rate limit.
    """
    import re

    if query in _VQD_CACHE:
        return _VQD_CACHE[query]
    url = _DDG_HOME + "?" + urllib.parse.urlencode(
        {"q": query, "iax": "images", "ia": "images"})
    req = urllib.request.Request(url, headers={"User-Agent": _UA})
    with urllib.request.urlopen(req, timeout=25) as resp:
        html = resp.read().decode("utf-8", "replace")
    m = re.search(r"vqd=([0-9][0-9-]*)", html)
    if not m:
        raise RuntimeError("DuckDuckGo did not return a vqd token")
    _VQD_CACHE[query] = m.group(1)
    return m.group(1)


def search_web_images(query: str, limit: int = 20):
    """DuckDuckGo image search -> [(title, url, width, height)]."""
    vqd = _ddg_vqd(query)
    url = _DDG_IMAGES + "?" + urllib.parse.urlencode(
        {"l": "us-en", "o": "json", "q": query, "vqd": vqd, "f": ",,,", "p": "1"})
    req = urllib.request.Request(
        url, headers={"User-Agent": _UA, "Referer": _DDG_HOME})
    data: dict = {}
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=25) as resp:
                data = json.load(resp)
            break
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < 3:
                time.sleep(8 * (attempt + 1))
                continue
            raise
    out = []
    for r in (data.get("results") or [])[:limit]:
        if not r.get("image"):
            continue
        out.append((r.get("title", ""), r["image"],
                    int(r.get("width") or 0), int(r.get("height") or 0)))
    return out


def search_sources(query: str):
    """Internet line-drawing sources for one query.

    Wikimedia Commons carries public-domain line art; the DuckDuckGo image
    index reaches the licensed-character coloring pages Commons has no copy
    of.  One web call per query keeps a run inside DuckDuckGo's rate
    limit; ranking + the ink gate then pick the usable tile.

    A source that is down or rate-limited yields nothing for THIS query — it
    must not abort the event, because the next query (and the next run)
    can still fill the tile.
    """
    out = []
    try:
        out += list(search_commons(query))
    except Exception as exc:  # noqa: BLE001
        print(f"  (commons unavailable for {query!r}: {exc})")
    try:
        out += search_web_images(query)
    except Exception as exc:  # noqa: BLE001
        print(f"  (web image search unavailable for {query!r}: {exc})")
    return out


def _norm_title(t: str) -> str:
    import unicodedata
    t = unicodedata.normalize("NFKD", t.lower())
    t = "".join(c for c in t if not unicodedata.combining(c))
    return "".join(c for c in t if c.isalnum())


def _is_generated_source(title: str, url: str) -> bool:
    """True when the hit is AI-generated art, not a drawing someone drew.

    The tile must be line art from the web — never a generator's output.  A
    hit announces that either in its title ("… on Craiyon",
    "… | BestColoringPages AI") or in its URL host, so both are checked, and a
    bare ``AI`` word is matched on word boundaries so ``paint``/``chair`` do
    not trip it.
    """
    low_title = title.lower()
    low_url = url.lower()
    if any(h in low_title or h in low_url for h in _GENERATED_TITLE_HINTS):
        return True
    if any(h in low_title for h in _GENERATED_HOSTS):
        return True  # Craiyon & co. name themselves in the title
    host = urllib.parse.urlsplit(low_url).netloc
    if any(h in host for h in _GENERATED_HOSTS):
        return True
    return bool(_AI_TOKEN.search(low_title) or _AI_TOKEN.search(low_url))


def _score_result(r, query: str = "", subject: str = "",
                  require: str = "", pool: list[str] | tuple[str, ...] = ()):
    """Score one candidate (title,url,w,h) for *query*; None = reject.

    ``subject`` is the character's distinctive word (see
    :func:`character_token`); when given it dominates the score, so a character
    drawing outranks a generic kid drawing of the same activity.

    ``require`` is the ACTIVITY's distinctive word (see :func:`action_token`):
    when given, a hit whose title does not name it is rejected outright.  The
    query is ``<character> <action> coloring page`` and a hit that only names
    the character ("22 Jigglypuff Coloring Pages") is not a drawing of the
    activity — it is a standing character, which is what the panel showed
    beside "J tennis 4pm".

    ``pool`` is the event's character pool: a title naming TWO of them
    ("Pikachu Eevee Coloring Page", "Skye and Rubble") draws several figures,
    which shrink to specks at tile size, so it ranks below a single character.
    """
    title, url, w, h = r
    if not url or not w or not h:
        return None
    if url.lower().split("?")[0].endswith(".svg"):
        return None  # no SVG rasterizer in the sync stage; Commons PNG/JPEG only
    if w > 6000 or h > 6000 or max(w, h) / max(1, min(w, h)) > 3.0:
        return None
    words = (query or "").split()
    subj = _norm_title(subject) if subject else (
        _norm_title(words[0]) if words else "")
    tokens = [_norm_title(t) for t in words if len(t) >= 4]
    tn = _norm_title(title)
    if _is_generated_source(title, url):
        return None  # AI-generated art is not an acceptable tile source
    if require and _norm_title(require) not in tn:
        return None  # names the character but not the activity
    if tokens and not any(t in tn for t in tokens):
        return None  # no query token in the title -> unrelated, reject
    s = 0
    if subj and subj in tn:
        s += 120  # the character itself — the panel is for the kids
    for t in tokens:
        if t in tn and t != subj:
            s += 25  # matches the action / other query words too
    if _names_several_characters(title, pool):
        s -= 60  # several figures shrink to specks at tile size
    if "map" in tn or "diagram" in tn or "seating" in tn:
        s -= 20
    # Line drawings are the ONLY acceptable tile source, so a line-art signal
    # must outrank a photo of the same subject; photos fail the ink gate.
    if any(h in tn or h in url.lower() for h in _LINE_ART_TITLE_HINTS):
        s += 80
    if any(h in tn for h in _PHOTO_TITLE_HINTS):
        s -= 40
    if any(h in tn for h in _MULTI_PANEL_HINTS):
        s -= 35
    if _GALLERY_LEAD.match(title):
        s -= 60  # "22 Jigglypuff Coloring Pages": a numbered gallery page
    if any(h in tn for h in _KID_TITLE_HINTS):
        s += 30
    if 300 <= w <= 4000:
        s += 2
    if min(w, h) / max(1, max(w, h)) >= 0.5:
        s += 1
    return s


def _names_several_characters(title: str,
                              pool: list[str] | tuple[str, ...]) -> bool:
    """True when *title* names two or more characters from the event's pool."""
    tn = _norm_title(title)
    hits = {_norm_title(character_token(c)) for c in pool}
    hits.discard("")
    return sum(1 for h in hits if h in tn) >= 2


def rank_candidates(results, query: str = "", subject: str = "",
                    require: str = "", pool: list[str] | tuple[str, ...] = ()):
    """Return results sorted best-first that match the query (rejecting none-fit)."""
    scored = [(_score_result(r, query, subject, require, pool), r)
              for r in results]
    scored = [(s, r) for s, r in scored if s is not None]
    scored.sort(key=lambda x: x[0], reverse=True)
    return [r for _, r in scored]


def pick_source(results, query: str = "", subject: str = "",
                require: str = "", pool: list[str] | tuple[str, ...] = ()):
    """Best candidate for *query*, or None if none fit.

    When a ``subject`` character was asked for, a candidate naming it always
    wins: the kids should see the character, not an anonymous kid, even though
    both illustrate "playing tennis".
    """
    ranked = rank_candidates(results, query, subject, require, pool)
    if subject:
        token = _norm_title(subject)
        named = [r for r in ranked if token in _norm_title(r[0])]
        if named:
            return named[0]
    return ranked[0] if ranked else None


def download(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": _UA})
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            if e.code == 429:
                time.sleep(3 * (attempt + 1))
                continue
            raise
    raise RuntimeError("image download rate-limited")


def to_1bit_png(raw: bytes, width: int, height: int, threshold: int,
                margin: int = TILE_MARGIN) -> bytes:
    """Rasterize a line drawing to a 1-bit tile, ASPECT-PRESERVING.

    Thin wrapper over :func:`family_calendar.art.rasterize_line_art` (the
    one implementation both this stage and the by-hand tool use): trim to the
    ink, threshold at full resolution, area-average the mask down, then fit
    and center the drawing on a white tile.  The old square resize squashed a
    portrait coloring page into an unrecognizable blob.
    """
    return rasterize_line_art(raw, width, height, threshold, margin)


# A line drawing is SPARSE ink around ENCLOSED white regions.  Measured on
# real stored tiles: line art has an ink fraction of 0.05-0.17 and 0.33-0.70
# of the tile as white interior (the character's body).  Two failure modes
# the ink range alone cannot catch:
#   - a big white coloring page cropped badly -> almost no ink (0.027) and no
#     interior (0.000): a blank tile;
#   - a coloring page with FILLED shapes -> 0.349 ink but only 0.019 interior:
#     a solid silhouette, not line work.
#   - a product MOCKUP (a page preview shot on a dark background) -> 0.23 ink,
#     0.21 interior, and a solid black slab where the mockup's shadow is.
# So the gate is: some ink, not mostly ink, real enclosed white area, and no
# large FILLED black region.  Measured on the stored tiles: line art's biggest
# filled blob is <= 0.015 of the tile, a mockup's shadow slab is 0.060.
LINE_ART_MIN_INK = 0.02
LINE_ART_MAX_INK = 0.45
LINE_ART_MIN_ENCLOSED = 0.15
LINE_ART_MAX_FILLED = 0.03

# The source-level crop in :mod:`family_calendar.art` removes a printed page
# frame only when it spans >= PRINT_FRAME_SPAN of the page.  Sites inset the
# border inside a white margin, so plenty of frames survive that crop and
# landed on the panel as a rectangle around the character (with the site's
# banner text inside it).  These two measurements catch the same furniture
# AFTER rasterization, where it is unambiguous:
#   - FRAME: one ink component whose bbox spans most of the tile but is hollow
#     (a page border).  Measured on the stored tiles: frames are 0.086-0.252
#     dense; a drawing's outline component is never both that big and that
#     hollow (a 20x20 hollow box at 0.297 density stays accepted).
#   - RULE: a straight ink run most of the tile long - the frame's side, or a
#     ruled "answer line" under a banner.  Line art's longest run is an eye or
#     a limb, <= 0.49 of the tile.
TILE_FRAME_SPAN = 0.80
TILE_FRAME_MAX_DENSITY = 0.26
TILE_MAX_RULE = 0.55


def _bits(png_bytes: bytes) -> tuple[bytes, int, int]:
    """Decode a 1-bit PNG into (row-major MSB-first bits, width, height)."""
    pil = _require_pillow()
    with pil.open(io.BytesIO(png_bytes)) as im:
        im = im.convert("1")
        w, h = im.size
        px = im.load()
        out = bytearray((w * h + 7) // 8)
        for y in range(h):
            for x in range(w):
                if px[x, y] == 0:  # black = ink
                    idx = y * w + x
                    out[idx // 8] |= 0x80 >> (idx % 8)
        return bytes(out), w, h


def _is_ink(bits: bytes, i: int) -> bool:
    return bool(bits[i // 8] & (0x80 >> (i % 8)))


def ink_fraction(png_bytes: bytes) -> float:
    """Fraction of ink pixels in a 1-bit tile (black = ink)."""
    bits, w, h = _bits(png_bytes)
    return sum(bin(b).count("1") for b in bits) / max(1, w * h)


def enclosed_white_fraction(png_bytes: bytes) -> float:
    """Fraction of the tile that is white and NOT reachable from the border.

    That is the "inside" of a line drawing.  A filled silhouette or a blank
    page has almost none; a real outline drawing has plenty.
    """
    from collections import deque

    bits, w, h = _bits(png_bytes)
    seen = bytearray(w * h)
    queue = deque()
    for i in range(w * h):
        x, y = i % w, i // w
        if (x in (0, w - 1) or y in (0, h - 1)) and not _is_ink(bits, i):
            seen[i] = 1
            queue.append(i)
    while queue:
        i = queue.popleft()
        x, y = i % w, i // w
        for nx, ny in ((x - 1, y), (x + 1, y), (x, y - 1), (x, y + 1)):
            if 0 <= nx < w and 0 <= ny < h:
                j = ny * w + nx
                if not seen[j] and not _is_ink(bits, j):
                    seen[j] = 1
                    queue.append(j)
    enclosed = sum(1 for i in range(w * h) if not _is_ink(bits, i) and not seen[i])
    return enclosed / max(1, w * h)


def largest_filled_fraction(png_bytes: bytes) -> float:
    """Largest SOLID black region in a 1-bit tile, as a fraction of the tile.

    "Solid" means every 3x3 neighbourhood of the pixel is ink — a filled
    slab, not a stroke.  Line art's biggest such region is an eye pupil or a
    filled ball (<= 0.015 of the tile); a product mockup's dark background
    shadow is one big slab.
    """
    from collections import deque

    bits, w, h = _bits(png_bytes)

    def ink(x, y):
        return _is_ink(bits, y * w + x)

    solid = bytearray(w * h)
    for y in range(1, h - 1):
        for x in range(1, w - 1):
            if ink(x, y) and all(ink(x + dx, y + dy)
                                 for dx in (-1, 0, 1) for dy in (-1, 0, 1)):
                solid[y * w + x] = 1
    seen = bytearray(w * h)
    best = 0
    for i in range(w * h):
        if not solid[i] or seen[i]:
            continue
        queue = deque([i])
        seen[i] = 1
        n = 0
        while queue:
            j = queue.popleft()
            n += 1
            x, y = j % w, j // w
            for nx, ny in ((x - 1, y), (x + 1, y), (x, y - 1), (x, y + 1)):
                if 0 <= nx < w and 0 <= ny < h:
                    k = ny * w + nx
                    if solid[k] and not seen[k]:
                        seen[k] = 1
                        queue.append(k)
        best = max(best, n)
    return best / max(1, w * h)


def _components(bits: bytes, w: int, h: int) -> list[tuple[int, int, int, int, int]]:
    """4-connected ink components as ``(x1, y1, x2, y2, cells)``."""
    from collections import deque

    seen = bytearray(w * h)
    out = []
    for i in range(w * h):
        if seen[i] or not _is_ink(bits, i):
            continue
        queue = deque([i])
        seen[i] = 1
        n = 0
        x1 = y1 = 1 << 30
        x2 = y2 = -1
        while queue:
            j = queue.popleft()
            n += 1
            x, y = j % w, j // w
            x1, y1 = min(x1, x), min(y1, y)
            x2, y2 = max(x2, x), max(y2, y)
            for nx, ny in ((x - 1, y), (x + 1, y), (x, y - 1), (x, y + 1)):
                if 0 <= nx < w and 0 <= ny < h:
                    k = ny * w + nx
                    if not seen[k] and _is_ink(bits, k):
                        seen[k] = 1
                        queue.append(k)
        out.append((x1, y1, x2, y2, n))
    return out


def longest_rule(png_bytes: bytes) -> float:
    """Longest straight ink run in the tile, as a fraction of its longer side.

    A page frame's side or a ruled answer line is one uninterrupted run most
    of the way across; a character's longest straight edge is an eye or a
    limb, well under half.
    """
    bits, w, h = _bits(png_bytes)
    best = 0
    for y in range(h):
        run = 0
        for x in range(w):
            run = run + 1 if _is_ink(bits, y * w + x) else 0
            best = max(best, run)
    for x in range(w):
        run = 0
        for y in range(h):
            run = run + 1 if _is_ink(bits, y * w + x) else 0
            best = max(best, run)
    return best / max(1, max(w, h))


def has_tile_frame(png_bytes: bytes) -> bool:
    """True when a hollow ink rectangle wraps most of the tile.

    That is the printed page border a coloring-page site draws around its
    art: the source-level crop only removes one that spans the whole page,
    so an inset border reached the panel as a box around the character.
    """
    bits, w, h = _bits(png_bytes)
    for x1, y1, x2, y2, n in _components(bits, w, h):
        bw, bh = x2 - x1 + 1, y2 - y1 + 1
        if (bw >= TILE_FRAME_SPAN * w and bh >= TILE_FRAME_SPAN * h
                and n / max(1, bw * bh) < TILE_FRAME_MAX_DENSITY):
            return True
    return False


def tile_defects(png_bytes: bytes) -> list[str]:
    """Everything wrong with a tile, as a list of short reason codes.

    Empty means the tile is outline line work with no page furniture - what
    the panel should show.  Each reason is measured, so the log names
    exactly why a candidate was skipped.
    """
    reasons = []
    ink = ink_fraction(png_bytes)
    if not LINE_ART_MIN_INK <= ink <= LINE_ART_MAX_INK:
        reasons.append(f"ink {ink:.2f}")
    enclosed = enclosed_white_fraction(png_bytes)
    if enclosed < LINE_ART_MIN_ENCLOSED:
        reasons.append(f"enclosed {enclosed:.2f}")
    filled = largest_filled_fraction(png_bytes)
    if filled > LINE_ART_MAX_FILLED:
        reasons.append(f"filled {filled:.2f}")
    rule = longest_rule(png_bytes)
    if rule > TILE_MAX_RULE:
        reasons.append(f"rule {rule:.2f}")
    if has_tile_frame(png_bytes):
        reasons.append("page frame")
    return reasons


def is_line_art(png_bytes: bytes) -> bool:
    """True when the 1-bit tile is outline line work, not a photo or a blob."""
    return not tile_defects(png_bytes)


# ---------------------------------------------------------------------------
# Cleanliness: among ACCEPTABLE tiles, which one reads at panel size?
# ---------------------------------------------------------------------------
# The gate above only rejects photos, blobs and page furniture.  Every tile
# that passes it still differs wildly in legibility: one drawing of a single
# character with a big white body reads instantly, while a coloring page that
# packs the character into a scene (grass, trees, ground lines, a caption)
# arrives as a mass of thin strokes that a 176x176 reflective panel turns
# into noise.  Measured on the stored tiles: the legible ones have a
# main component covering 0.5-0.75 of the tile with 0.2-0.4 enclosed white
# and under 2 % fragmented ink; the noisy ones carry 150-250 components,
# 3-18 % fragmented ink and white split into dozens of slivers.
# The weights below order candidates by that difference (higher = cleaner);
# they are a RANKING, never a gate — an event with only busy pages still gets
# one.
_CLEAN_MAIN_BOX_WEIGHT = 3.0
_CLEAN_ENCLOSED_WEIGHT = 2.0
_CLEAN_FRAGMENT_WEIGHT = 8.0
_CLEAN_SPECK_WEIGHT = 4.0
_CLEAN_COMPONENT_WEIGHT = 0.02
# An ink pixel with one or zero orthogonal ink neighbours is a stroke end or
# an isolated dot: real line art is made of runs, so a high share of them
# means the drawing has been shredded by the downscale (fine hatching, grass,
# foliage).  This measures FRAGMENTATION, not stroke width - a 1-px line has
# interior pixels with two neighbours and is not counted.
_MAX_INK_NEIGHBOURS = 1
# A component below this share of the tile is a speck, not part of a figure.
_SPECK_FRAC = 0.003
# Cleanliness floor for a tile to count as a LEGIBLE drawing.  Below it the
# tile has no single dominant figure (a grid of small faces, a character
# scattered into scenery) or its ink is shredded.  Measured on the stored
# tiles: every legible single-figure drawing scored >= +0.24, while
# the collages and scene pages sat at -0.8..-2.4.  Used only to decide
# whether a page's claim to show the kid's CHARACTER is worth locking in -
# never to reject an event's only candidate.
CLEAN_MIN_LEGIBLE = 0.0


def fragmented_ink_fraction(png_bytes: bytes) -> float:
    """Share of ink pixels that are stroke ends or isolated dots.

    A pixel with at most one orthogonal ink neighbour starts or ends a run;
    a legible line drawing has few of them relative to its ink, while a
    downscaled scene page is mostly ends and specks.
    """
    bits, w, h = _bits(png_bytes)

    def ink(x, y):
        return _is_ink(bits, y * w + x)

    ink_total = 0
    ends = 0
    for y in range(1, h - 1):
        for x in range(1, w - 1):
            if not ink(x, y):
                continue
            ink_total += 1
            n = (ink(x + 1, y) + ink(x - 1, y) + ink(x, y + 1) + ink(x, y - 1))
            if n <= _MAX_INK_NEIGHBOURS:
                ends += 1
    return ends / max(1, ink_total)


def speck_fraction(png_bytes: bytes) -> float:
    """Share of ink held by components too small to be part of a figure."""
    bits, w, h = _bits(png_bytes)
    comps = _components(bits, w, h)
    total = sum(c[4] for c in comps)
    if not total:
        return 0.0
    specks = sum(c[4] for c in comps if c[4] < _SPECK_FRAC * w * h)
    return specks / total


def tile_cleanliness(png_bytes: bytes) -> float:
    """How legibly a 1-bit tile reads at panel size; higher is cleaner.

    Ranks the tiles that already passed :func:`tile_defects`: a single figure
    filling the tile with a large enclosed body interior and few stray
    strokes scores high; a scene-packed page (foliage, ground lines, a
    caption, several characters) scores low.  Never a gate.
    """
    bits, w, h = _bits(png_bytes)
    comps = _components(bits, w, h)
    if not comps:
        return -1e9
    x1, y1, x2, y2, _ = max(
        comps, key=lambda c: (c[2] - c[0] + 1) * (c[3] - c[1] + 1))
    main_box = (x2 - x1 + 1) * (y2 - y1 + 1) / (w * h)
    enclosed = enclosed_white_fraction(png_bytes)
    fragmented = fragmented_ink_fraction(png_bytes)
    speck = speck_fraction(png_bytes)
    return (
        _CLEAN_MAIN_BOX_WEIGHT * main_box
        + _CLEAN_ENCLOSED_WEIGHT * enclosed
        - _CLEAN_FRAGMENT_WEIGHT * fragmented
        - _CLEAN_SPECK_WEIGHT * speck
        - _CLEAN_COMPONENT_WEIGHT * min(len(comps), 60)
    )


def kid_events_needing_pics(cal, pic_store, force: bool = False,
                            since_days: int = 0, limit: int = 0,
                            keys: tuple[str, ...] = ()) -> list[tuple]:
    """Events missing a pic; ``since_days`` also includes recent (past) events.

    Default window is future events only.  ``force=True, since_days=N`` is the
    backfill path: every kid event that started within the last N days (or is
    still upcoming) is regenerated, so a tile picked under an old subject rule
    gets replaced.  ``limit`` caps the batch, nearest events first.  ``keys``
    narrows to the events carrying those ``pic`` keys (targeted regeneration
    after a subject-rule change, without re-rolling every tile).

    Rows come from ``cal.events_for_pics(cutoff_ms, now_ms)`` — live kid
    events (non-empty participants, a ``pic`` key) ordered nearest-now first —
    so the store owns the query and this works on every backend.
    """
    have = set(pic_store.keys()) if not force else set()
    now_ms = int(time.time() * 1000)
    cutoff_ms = now_ms - since_days * 86400_000
    rows = cal.events_for_pics(cutoff_ms, now_ms)
    needed = [r for r in rows if r[2] not in have]
    if keys:
        wanted = set(keys)
        needed = [r for r in needed if r[2] in wanted]
    return needed[:limit] if limit > 0 else needed


def run_pics(cfg, dry_run: bool = False, force: bool = False, since_days: int = 0,
             limit: int = 0, keys: tuple[str, ...] = (),
             threshold: int | None = None, kids: tuple[str, ...] = ()) -> int:
    """Fill missing picture tiles for ``cfg``'s calendar; returns a process code.

    ``dry_run`` lists the events/keys that need a pic without searching or
    storing.  ``force`` regenerates even stored keys; ``since_days`` backfills
    recent (past) events; ``limit`` caps the batch nearest-first; ``keys``
    narrows to specific pic keys; ``kids`` scopes the run to events carrying
    one of those family members as a participant.  ``threshold`` defaults to
    ``cfg.pictures.threshold``; the tile size is ``cfg.pictures.tile_w`` x
    ``cfg.pictures.tile_h``.  Returns 0 on success (or nothing to do), 1 when
    any event failed or the store is unreachable.
    """
    _prefer_ipv4()

    want = {k.strip().lower() for k in kids if k and k.strip()}
    known = {k.name.lower() for k in cfg.kids}
    for k in want:
        if k not in known:
            print(f"ERROR: kid {k!r} is not in the config's kids list "
                  f"({', '.join(sorted(known)) or 'none configured'})",
                  file=sys.stderr)
            return 1

    if threshold is None:
        threshold = int(cfg.pictures.threshold)
    else:
        threshold = int(threshold)

    try:
        cal, pic_store = open_stores(cfg.resolve_database())
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR: picture store unavailable at {cfg.database!r}: {exc}",
              file=sys.stderr)
        return 1

    tw, th = int(cfg.pictures.tile_w), int(cfg.pictures.tile_h)

    needed = kid_events_needing_pics(cal, pic_store, force=force,
                                     since_days=since_days,
                                     limit=limit,
                                     keys=tuple(keys))
    if want:
        needed = [r for r in needed
                  if want.intersection(p.strip().lower() for p in (r[3] or []))]
    if dry_run:
        print(f"=== {len(needed)} kid event(s) need a pic ===")
        for _uid, title, pic, participants in needed:
            combo = build_queries(title, participants or [], cfg, uid=_uid)
            print(f"  {pic}  {','.join(participants):<14} {title} -> "
                  f"{combo['character']} {combo['action'] or '(no activity)'} "
                  f"queries={combo['queries']}")
        pic_store.close()
        cal.close()
        return 0

    done, failed = 0, 0
    # ONE DRAWING PER EVENT: md5(art) -> pic_key already in use.  A recurring
    # series shares a title, so two occurrences can resolve the same web image;
    # storing it twice makes the panel show one drawing for the whole series.
    # A repeat still OUTRANKS an anonymous kid (candidate_key's ``distinct``
    # slot), so an event whose only themed art is already taken keeps the
    # themed drawing instead of dropping to a generic kid.
    used = pic_store.art_hashes()
    for _uid, title, pic, participants in needed:
        combo = build_queries(title, participants or [], cfg, uid=_uid)
        # This event's own art never blocks itself (a force regeneration
        # replaces it), and art just replaced by another event is free again.
        used = {h: k for h, k in used.items() if k != pic}
        queries = combo["queries"]
        print(f"== {pic} ({','.join(participants)}): '{title}' -> "
              f"{combo['character']} {combo['action'] or '(no activity)'} "
              f"{queries} [commons + web line-art]")
        try:
            stored = False
            # Query-by-query, scoring EVERY acceptable candidate for
            # legibility and keeping the best across all queries.  Taking the
            # first acceptable hit is what put a character packed into grass
            # and trees on the panel: it passed the defect gate and the
            # ranker, but at panel size it reads as noise.
            #
            # Priority, in order:
            #   1. the tile names the event's THEMED CHARACTER - the kids
            #      follow these shows, and an anonymous kid doing the activity
            #      is what the panel showed when the character came second;
            #   2. the tile draws the event's ACTIVITY - "W Ninja Warrior"
            #      should show the character mid-martial-arts, not standing
            #      about; within the character class this decides;
            #   3. higher LEGIBILITY (tile_cleanliness).
            # A tile naming BOTH is the ideal and stops the loop; a legible
            # character that is merely standing keeps searching (another
            # query can return it mid-activity).  Cleanliness is a RANKING
            # plus one floor (CLEAN_MIN_LEGIBLE) for the first two
            # preferences, not a gate: an event whose every candidate is busy
            # still gets its best drawing rather than no drawing at all.
            subject_token = _norm_title(combo["subject"])
            action_token_n = _norm_title(combo["action_token"])
            pool = character_pool(participants or [], cfg)
            overall = None  # (key, cand, png, w, h)
            # Titles rejected on the PAGE's own structure, not on the bytes of
            # one URL: a collection page ("Hei Hei Coloring Page Coloring
            # Pages") serves several URLs of the SAME collage, and the search
            # returns them under one title.  Re-fetching the sibling URL
            # re-measures the same page, and when the collage's figures touch
            # they merge into ONE ink component, so the figure count that
            # rejected the first URL reads as a single figure on the second and
            # the pile gets stored.  Skip the title outright once it is known
            # to be a sheet: it also saves the download and a DDG hit.
            bad_titles: set[str] = set()
            for q in queries:
                results = search_sources(q)
                for cand in rank_candidates(
                        results, q, combo["subject"], pool=pool)[:8]:
                    title_n = _norm_title(cand[0])
                    if title_n in bad_titles:
                        print(f"   same page already rejected - skipping "
                              f"{cand[0]!r}")
                        continue
                    names_subject = bool(subject_token) and subject_token in title_n
                    names_action = bool(action_token_n) and action_token_n in title_n
                    rival = rival_in_title(combo["character"], cand[0], cfg)
                    if rival:
                        print(f"   names the rival {rival!r} — skipping "
                              f"{cand[0]!r}")
                        bad_titles.add(title_n)
                        continue
                    _, url, w, h = cand
                    try:
                        raw = download(url)
                        span, n_figures, share = page_structure(
                            raw, threshold)
                        if is_print_sheet_structure(span, n_figures, share):
                            print(f"   print sheet ({n_figures} figures, "
                                  f"span {span:.2f}, share {share:.2f}) — "
                                  f"skipping {cand[0]!r}")
                            bad_titles.add(title_n)
                            continue
                        # A page that does NOT name the event's activity is
                        # a standing character / cast sheet: two figures
                        # there (a second creature beside the featured one)
                        # pass the sheet gate at 2 figures and then
                        # read as the wrong animal at panel size.  An ACTIVITY
                        # page may carry a racket/ball/opponent, so the
                        # extra blob is not a reason to reject it.
                        if not solo_figure_ok(names_action, n_figures):
                            print(f"   {n_figures} figures in a page that "
                                  f"does not draw the activity — "
                                  f"skipping {cand[0]!r}")
                            bad_titles.add(title_n)
                            continue
                        aspect = content_aspect(raw, threshold)
                        if aspect is not None and not (
                                1 / MAX_CONTENT_ASPECT <= aspect <= MAX_CONTENT_ASPECT):
                            print(f"   content is a {aspect:.1f}:1 strip — skipping "
                                  f"{cand[0]!r}")
                            continue
                        png = to_1bit_png(raw, tw, th, threshold)
                        defects = tile_defects(png)
                        if defects:
                            print(f"   not line art ({', '.join(defects)})"
                                  f" — skipping {cand[0]!r}")
                            continue
                        digest = hashlib.md5(png).hexdigest()
                        duplicate = digest in used
                        clean = tile_cleanliness(png)
                        key = candidate_key(clean, names_action, names_subject,
                                            distinct=not duplicate)
                        print(f"   candidate {cand[0]!r} clean={clean:+.2f} "
                              f"subject={int(names_subject)} "
                              f"action={int(names_action)}"
                              + (f" (same drawing as {used[digest]})"
                                 if duplicate else ""))
                        if overall is None or key > overall[0]:
                            overall = (key, cand, png, w, h)
                    except Exception as exc2:  # noqa: BLE001
                        print(f"   candidate failed ({cand[0]!r}): {exc2}")
                        continue
                if overall is not None and is_ideal_tile(overall[0]):
                    break  # themed character, legible, drawing the activity
                time.sleep(1.0)  # one search per second: DDG 429s a burst
            if overall is not None:
                key, cand, png, w, h = overall
                rec = pic_store.put(pic, png, tw, th)
                used[hashlib.md5(png).hexdigest()] = pic
                print(f"   stored {pic}: {cand[0]} ({w}x{h}) -> "
                      f"{rec['width']}x{rec['height']} {rec['mime']} "
                      f"{len(rec['bytes'])}B clean={key[4]:+.2f}"
                      + ("" if key[3] else " (repeat: no distinct drawing)"))
                done += 1
                stored = True
            if not stored:
                print(f"   no acceptable image for {queries!r}")
                failed += 1
        except Exception as exc:  # noqa: BLE001
            print(f"   FAILED for {queries[0]!r}: {exc}")
            failed += 1
        time.sleep(1.0)
    print(f"=== done: {done} stored, {failed} failed ===")
    pic_store.close()
    cal.close()
    return 0 if failed == 0 else 1
