"""Configuration for the family-calendar project.

Everything site-specific — the kids, their themes, the calendar ids, the
database — lives in a YAML config file, so the code ships with no personal
data.  Resolution order for the config path:

1. ``--config`` CLI argument (passed to :func:`load_config`)
2. ``FC_CONFIG`` environment variable
3. ``./family-calendar.yaml`` (the working directory)
4. ``~/.config/family-calendar/config.yaml``

``family-calendar init`` writes a commented template to start from.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any

import yaml

DEFAULT_CONFIG_NAME = "family-calendar.yaml"


@dataclass
class Kid:
    """One tracked person: identity + the cartoon themes their panel draws.

    ``word`` is the fallback noun used by the picture stage when no themed
    character drawing is available ("girl", "boy", "kid").  ``aliases`` and
    ``initials`` feed the title heuristic: an event titled "A tennis 4pm" or
    "Alexandra's recital" is matched to this kid without needing them as a
    Google attendee.
    """

    name: str
    email: str = ""
    aliases: tuple[str, ...] = ()
    initials: tuple[str, ...] = ()
    word: str = "kid"
    characters: tuple[str, ...] = ()

    def name_tokens(self) -> tuple[str, ...]:
        """Lowercase tokens the title heuristic matches on."""
        return tuple(sorted({self.name.lower(), *(a.lower() for a in self.aliases)}))


@dataclass
class GoogleCfg:
    token: str = "~/.config/family-calendar/google_token.json"
    client_secrets: str = "~/.config/family-calendar/client_secrets.json"
    calendar: str = "primary"  # which Google calendar to read


@dataclass
class WeatherCfg:
    lat: float | None = None
    lon: float | None = None
    ttl_s: float = 900.0

    def enabled(self) -> bool:
        return self.lat is not None and self.lon is not None


@dataclass
class ServerCfg:
    tcp_host: str = "0.0.0.0"
    tcp_port: int = 4247
    web_host: str = "127.0.0.1"
    web_port: int = 8080


@dataclass
class PicturesCfg:
    enabled: bool = True
    tile_w: int = 176
    tile_h: int = 176
    threshold: int = 140
    # Characters for events with no tracked kid on them.
    generic_characters: tuple[str, ...] = ("bluey", "peppa pig", "spongebob squarepants")
    # subject -> better web-search phrase ("heihei" -> "moana heihei chicken")
    character_search: dict[str, str] = field(default_factory=dict)
    # subject -> rival cast members whose name in a candidate title rejects it
    character_rivals: dict[str, list[str]] = field(default_factory=dict)
    # kid name -> {action phrase -> pinned character}
    action_pins: dict[str, dict[str, str]] = field(default_factory=dict)
    # event-title keyword -> activity phrase ("tennis" -> "playing tennis")
    activities: dict[str, str] = field(default_factory=dict)


@dataclass
class Config:
    calendar_id: str = "family"
    timezone: str = "America/New_York"
    window_days: int = 14
    # sqlite:///family_calendar.db (default) or postgresql://user:pass@host:5432/db
    database: str = "sqlite:///family_calendar.db"
    google: GoogleCfg = field(default_factory=GoogleCfg)
    weather: WeatherCfg = field(default_factory=WeatherCfg)
    server: ServerCfg = field(default_factory=ServerCfg)
    pictures: PicturesCfg = field(default_factory=PicturesCfg)
    kids: list[Kid] = field(default_factory=list)
    # where this config was loaded from; relative sqlite paths anchor HERE, so
    # every runtime artifact (DB, tokens) stays inside the user's home/clone
    # no matter what the current working directory is (rule: a shared machine
    # must never grow a database in /tmp or /var because of a wrong cwd).
    source_path: str | None = None

    def kid(self, name: str) -> Kid | None:
        low = name.strip().lower()
        for k in self.kids:
            if k.name.lower() == low:
                return k
        return None

    def anchor_dir(self) -> str:
        """Directory runtime artifacts resolve against (the clone/config dir)."""
        if self.source_path:
            return os.path.dirname(os.path.abspath(self.source_path))
        return os.getcwd()

    def resolve_database(self) -> str:
        """Anchor a relative ``sqlite:///`` path to the config's directory.

        A PostgreSQL URL (or any non-sqlite URL) is returned untouched; an
        absolute sqlite path too.  A relative one becomes
        ``sqlite:///<config dir>/<path>`` so the database is clone-local and
        inside the user's home even when the process runs from elsewhere.
        """
        url = self.database
        if url.startswith("sqlite:///"):
            rest = url[len("sqlite:///"):]
            if not rest.startswith("/"):
                return "sqlite:///" + os.path.join(self.anchor_dir(), rest)
        return url


def default_config_paths() -> list[str]:
    return [
        os.environ.get("FC_CONFIG", ""),
        os.path.join(os.getcwd(), DEFAULT_CONFIG_NAME),
        os.path.expanduser("~/.config/family-calendar/config.yaml"),
    ]


def find_config(explicit: str | None = None) -> str | None:
    if explicit:
        return explicit if os.path.exists(explicit) else None
    for p in default_config_paths():
        if p and os.path.exists(p):
            return p
    return None


def _kid_from_dict(d: dict[str, Any]) -> Kid:
    return Kid(
        name=str(d.get("name", "")).strip(),
        email=str(d.get("email", "")).strip(),
        aliases=tuple(str(a) for a in d.get("aliases", [])),
        initials=tuple(str(i) for i in d.get("initials", [])),
        word=str(d.get("word", "kid")).strip() or "kid",
        characters=tuple(str(c).strip() for c in d.get("characters", []) if str(c).strip()),
    )


def load_config(path: str | None = None) -> Config:
    """Load the YAML config; unknown keys are ignored so the file can carry notes."""
    real = find_config(path)
    if real is None:
        raise FileNotFoundError(
            "no family-calendar config found — run 'family-calendar init' or "
            "pass --config / set FC_CONFIG"
        )
    with open(real) as f:
        raw = yaml.safe_load(f) or {}

    cfg = Config(
        calendar_id=str(raw.get("calendar_id", "family")),
        timezone=str(raw.get("timezone", "America/New_York")),
        window_days=int(raw.get("window_days", 14)),
        database=str(raw.get("database", "sqlite:///family_calendar.db")),
    )
    # env override so students can point runs at a scratch DB without editing
    cfg.database = os.environ.get("FC_DB", cfg.database)

    g = raw.get("google", {}) or {}
    cfg.google = GoogleCfg(
        token=str(g.get("token", cfg.google.token)),
        client_secrets=str(g.get("client_secrets", cfg.google.client_secrets)),
        calendar=str(g.get("calendar", "primary")),
    )
    w = raw.get("weather", {}) or {}
    cfg.weather = WeatherCfg(
        lat=(float(w["lat"]) if w.get("lat") is not None else None),
        lon=(float(w["lon"]) if w.get("lon") is not None else None),
        ttl_s=float(w.get("ttl_s", 900.0)),
    )
    s = raw.get("server", {}) or {}
    cfg.server = ServerCfg(
        tcp_host=str(s.get("tcp_host", "0.0.0.0")),
        tcp_port=int(s.get("tcp_port", 4247)),
        web_host=str(s.get("web_host", "127.0.0.1")),
        web_port=int(s.get("web_port", 8080)),
    )
    p = raw.get("pictures", {}) or {}
    tile = str(p.get("tile", "176x176"))
    try:
        tw, th = (int(x) for x in tile.lower().split("x"))
    except ValueError:
        tw, th = 176, 176
    cfg.pictures = PicturesCfg(
        enabled=bool(p.get("enabled", True)),
        tile_w=tw,
        tile_h=th,
        threshold=int(p.get("threshold", 140)),
        generic_characters=tuple(
            str(c).strip() for c in p.get("generic_characters", list(cfg.pictures.generic_characters))
            if str(c).strip()),
        character_search={str(k): str(v) for k, v in (p.get("character_search", {}) or {}).items()},
        character_rivals={str(k): [str(x) for x in v]
                          for k, v in (p.get("character_rivals", {}) or {}).items()},
        action_pins={str(k): {str(a): str(c) for a, c in v.items()}
                     for k, v in (p.get("action_pins", {}) or {}).items()},
        activities={str(k): str(v) for k, v in (p.get("activities", {}) or {}).items()},
    )
    cfg.kids = [_kid_from_dict(d) for d in raw.get("kids", []) if isinstance(d, dict) and d.get("name")]
    cfg.kids.sort(key=lambda k: k.name.lower())
    cfg.source_path = os.path.abspath(real)
    return cfg


TEMPLATE = """\
# family-calendar configuration — copy to family-calendar.yaml and edit.
# Kids' real emails/names live ONLY here; keep this file out of git
# (.gitignore ships with the repo) and share config.example.yaml instead.

calendar_id: family          # logical calendar id served to displays
timezone: America/New_York   # interprets all-day events
window_days: 14              # how far ahead to scan Google Calendar

# SQLite by default (zero setup).  For Postgres use e.g.
#   database: postgresql://user:pass@host:5432/familycalendar
database: sqlite:///family_calendar.db

google:
  token: ~/.config/family-calendar/google_token.json        # written by `family-calendar auth`
  client_secrets: ~/.config/family-calendar/client_secrets.json  # OAuth *desktop app* client
  calendar: primary

# Optional: attach current conditions + per-event forecasts (Open-Meteo, no key).
# weather:
#   lat: 40.2
#   lon: -74.7

server:
  tcp_host: 0.0.0.0   # the RoboDog panel reads framed TCP here
  tcp_port: 4247
  web_host: 127.0.0.1 # the human/agent web viewer
  web_port: 8080

kids:
  - name: alex
    email: alex@example.com      # matched against event attendees
    aliases: [alexandra]         # also matched in event titles
    initials: [A]                # "A tennis 4pm" -> alex
    word: girl                   # fallback noun when no character art exists
    characters: [pikachu, eevee, charmander, squirtle]   # this kid's themes
  - name: sam
    email: sam@example.com
    initials: [S]
    word: boy
    characters: [bluey, bingo]

pictures:
  enabled: true
  tile: 176x176       # the RoboDog headline slot
  threshold: 140      # 1-bit ink threshold
  generic_characters: [bluey, "peppa pig", "spongebob squarepants"]
  # Optional overrides (see README "Pictures"):
  # character_search: {heihei: "moana heihei chicken"}
  # character_rivals: {heihei: [maui, pua, tamatoa]}
  # action_pins: {sam: {"doing martial arts": heihei}}
  # activities: {tennis: "playing tennis", dentist: "at the dentist"}
"""


def write_template(path: str) -> str:
    if os.path.exists(path):
        raise FileExistsError(f"{path} already exists")
    with open(path, "w") as f:
        f.write(TEMPLATE)
    return path
