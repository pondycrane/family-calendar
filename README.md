# family-calendar

A self-hostable family calendar with a real screen: sync events from Google
Calendar, illustrate each kid's events with themed line-art tiles, and render
the whole thing on a **Waveshare ESP32-S3 + RLCD-4.2 reflective panel** (the
"RoboDog" display — 400×300, 1-bit black & white, ~1 mA between syncs).

Extracted from [pondycrane/LMAO](https://github.com/pondycrane/LMAO) (MIT) so
anyone — including AI-agent-class students — can run the entire pipeline on
their own hardware for $0 beyond the board itself.

```
Google Calendar ──sync──▶ SQLite (or Postgres) ──framed TCP :4247──▶ the panel
                                │
                                └──web viewer :8080──▶ your browser
```

- **sync** — pull upcoming events, tag them per kid (attendee *or* title
  heuristic: "A tennis 4pm" → alex), delta-sync with tombstones so moves and
  cancellations propagate.
- **pics** — for each kid event, pick one of *their* cartoon characters,
  search the web (Wikimedia Commons + DuckDuckGo, keyless, no AI generation)
  for a line drawing of that character *doing the activity*, trim it to its
  ink and store it as a 176×176 1-bit tile. Deterministic per event
  occurrence; a quality gate rejects photos, collages and page furniture.
- **serve** — the panel protocol (4-byte length-prefixed protobuf over TCP)
  plus a tiny web viewer and a JSON API, one process.
- **flash** — ESP-IDF firmware for the board in `robodog_client/`.

## Quickstart

```sh
pip install -e ".[google]"          # sqlite + viewer need nothing else
family-calendar init                # writes ./family-calendar.yaml
$EDITOR family-calendar.yaml        # your kids, your timezone
family-calendar auth                # one-time Google OAuth (desktop client)
family-calendar sync --dry-run      # look before you write
family-calendar sync
family-calendar pics --dry-run      # what queries would run per event
family-calendar pics
family-calendar list                # what's upcoming, per kid
family-calendar serve               # panel TCP :4247 + web viewer :8080
```

Open <http://127.0.0.1:8080/> to see it, or test without Google at all:

```sh
family-calendar add --title "J tennis 4pm" --start "2026-11-28 15:00" --kids alex
family-calendar list
```

Then flash a board (next section) and point it at the machine running `serve`.

## Flash the RoboDog panel

Hardware: Waveshare ESP32-S3-DevKitC-1 (N16R8) + Waveshare 4.2" RLCD (ST7305).
Wiring table and details: [`robodog_client/README.md`](robodog_client/README.md).

```sh
cd robodog_client
./build.sh                          # espressif/idf Docker image, u8g2 fetched
FC_WIFI_SSID=... FC_WIFI_PASS=... \
  ./flash.sh -- --port /dev/ttyACM0 --kid-name alex
```

- `--kid-name` makes the board a kid-dedicated panel; omit it for family mode.
  **The name must equal a `kids[].name` in the server's `family-calendar.yaml`**
  — the board sends it as the `participant` filter, and the server matches it
  against the participant tags the sync wrote.  Credentials go into the board's
  NVS at flash time — never compiled into the image (a local, gitignored
  `main/local_secrets.h` works too).
- The board reads `server_host` from its NVS (`FC_SERVER_HOST` / `--server-host`
  at flash time); set it to the machine running `family-calendar serve`.
- One sync per ~30–60 min, framed TCP, delta watermark — the same wire
  contract documented in `robodog_client/README.md`.

## How the pieces fit

| Path | File | What it does |
|---|---|---|
| store | `src/family_calendar/store.py` | `cal_events` + `cal_pics`; SQLite default, Postgres optional; DB-clock `updated_ms` watermark, hard-DELETE → tombstone |
| sync | `src/family_calendar/sync.py`, `gcal.py` | Google → store; upsert by uid; retracts occurrences Google no longer lists (never touches hand-written rows) |
| pics | `src/family_calendar/pics.py`, `art.py` | query building (character × activity), web search, ink trim, tile quality gate |
| wire | `src/family_calendar/bundle.py`, `tcp_api.py`, `proto/` | one bundle assembler; full fetch = truth, delta = changed rows; headline event carries the one `pic_data` tile |
| weather | `src/family_calendar/weather.py` | optional Open-Meteo forecast riding the calendar reply |
| viewer | `src/family_calendar/viewer.py` | HTML + `/api/events` JSON |
| firmware | `robodog_client/` | ESP-IDF C: lwIP client, NVS cache, ST7305 renderer, light-sleep power story |

## Configuration

Everything personal lives in `family-calendar.yaml` (gitignored). See
[`config.example.yaml`](config.example.yaml). Notes:

- **Kids**: `name` is the family member's identifier — it becomes the
  `participants` tag on every synced event, the picture theme's owner, and the
  string a kid-dedicated panel filters on (the board's `--kid-name` must
  **match a `name` here**). `email` matches Google attendees; `aliases`/
  `initials` match event titles; `characters` is that kid's theme pool the
  picture stage rotates through (seeded per event occurrence, so a weekly
  "tennis" shows a different character each week but never reshuffles on
  re-run). **Scope a job to one member** with `sync --kid alex` /
  `pics --kid alex` (repeatable; a kid-scoped sync never retracts the other
  kids' rows).
- **Pictures**: `character_search` gives a better web-search phrase for a weak
  subject; `character_rivals` rejects pages advertising another cast member;
  `action_pins` pins one action to one character; `activities` extends the
  built-in event-title → activity-phrase map.
- **Database**: `sqlite:///family_calendar.db` by default — a relative sqlite
  path anchors to the config file's directory (clone-local, inside your home)
  and `postgresql://user:pass@host/db` uses the original Postgres DDL with its
  triggers (raw `psql` edits stay syncable there).
- **Env overrides**: `FC_CONFIG`, `FC_DB`, `FC_WEATHER_LAT/LON/TTL_S`,
  `FC_WIFI_SSID/PASS`, `FC_SERVER_HOST` (flash-time NVS).

## For the AI-agent classroom

This repo is deliberately small enough to read end-to-end and full of
open-ended extension points — good project territory:

- Add a **display client** for a different screen (the JSON API and the framed
  TCP protocol are both stable contracts; `/api/events?since_ms=0` is all a
  client needs).
- Add an **image source** to the picture stage (`search_sources()` is
  source-agnostic; Commons + DuckDuckGo are the shipped ones).
- Teach an agent to run the pipeline: `sync --dry-run`, read the plan, decide,
  then write. The `add`/`pics-add` commands exist so an agent can populate and
  illustrate a calendar with no Google credentials at all.
- Wire the viewer API into a voice assistant, a phone widget, a Matrix bot…

## Running it on a Linux machine (no Kubernetes, no Docker)

Everything is plain Python + SQLite (or Postgres if you choose it); the only
container in the repo is the ESP-IDF build image for the firmware, which is
optional unless you flash boards.

### Shared machine, multiple users

The design assumption is **one clone + one runtime per user on a shared box**:

- Each clone carries its own SQLite database (`sqlite:///family_calendar.db`
  anchors to the CONFIG file's directory — not the process cwd — so the DB
  stays clone-local and inside your home even when a cron or agent runs the
  command from elsewhere) and its own Google token
  (`~/.config/family-calendar/google_token.json` is per-user). The SQLite
  *engine* is the shared system library (Python's stdlib `sqlite3` — nothing
  to install per user); only the DB file is per clone. Nothing is shared
  except the LAN.
- **Ports are per user**: only one process can hold `server.tcp_port: 4247`
  and `server.web_port: 8080`. Pick a distinct pair per user in YOUR
  `family-calendar.yaml` (e.g. offset by your uid: 4247+uid, 8080+uid); every
  RoboDog then points its `server_host:port` at its owner's instance. `serve`
  fails with a clear message if a port is taken.
- Job names don't collide: each user runs their own **systemd user units**
  (below), so `family-calendar-sync` exists once per user by design. Never
  install these as root system units with a fixed `User=` — that is exactly
  the multi-user collision this design avoids.
- Never run another user's sync against your token: the Google token and the
  store are per clone, and a sync writes into whichever DB its config points
  at. Point `FC_CONFIG`/`FC_DB` at your own files only.

### systemd user units (survive logout with linger)

Per user, with the venv inside the clone (adjust the clone path):

```sh
cd ~/family-calendar && python3 -m venv .venv
.venv/bin/pip install -e ".[google]"
mkdir -p ~/.config/systemd/user
loginctl enable-linger "$USER"        # run jobs without an active login
```

`~/.config/systemd/user/family-calendar-sync.service` (hourly sync + pics):

```ini
[Unit]
Description=family-calendar sync (Google -> store -> tiles)

[Service]
Type=oneshot
WorkingDirectory=%h/family-calendar
ExecStart=%h/family-calendar/.venv/bin/family-calendar sync --yes
ExecStartPost=%h/family-calendar/.venv/bin/family-calendar pics
```

`~/.config/systemd/user/family-calendar-sync.timer`:

```ini
[Unit]
Description=hourly family-calendar sync

[Timer]
OnCalendar=hourly
Persistent=true

[Install]
WantedBy=timers.target
```

`~/.config/systemd/user/family-calendar-serve.service` (the panel's TCP
service + web viewer, always on):

```ini
[Unit]
Description=family-calendar server (panel TCP + web viewer)
After=network-online.target

[Service]
WorkingDirectory=%h/family-calendar
ExecStart=%h/family-calendar/.venv/bin/family-calendar serve
Restart=on-failure

[Install]
WantedBy=default.target
```

```sh
systemctl --user daemon-reload
systemctl --user enable --now family-calendar-sync.timer family-calendar-serve
journalctl --user -u family-calendar-serve -f
```

`WorkingDirectory=%h/family-calendar` is what makes the relative SQLite path
(and `pics`' asset lookups) resolve inside YOUR clone. The Google token is an
authorized-user refresh token stored per user at
`~/.config/family-calendar/google_token.json` (mode 600); scope is read-only
calendar.

## Development

After cloning, install the pre-commit secret gate (idempotent; scans every
commit's staged changes for credentials — gitleaks when available, a built-in
pattern scan otherwise, failing closed on scan errors):

```sh
bash tools/install_hooks.sh
```

`family-calendar.yaml` (your real config, kids' emails included) and any
`*.key`/`token.json`/`local_secrets.h` are refused by name outright —
`config.example.yaml` is the committable template. Emergency bypass for a
false positive: `FC_SKIP_SECRET_SCAN=1 git commit ...`.

## Operational notes

- `serve` binds the web viewer to `127.0.0.1` by default and the panel TCP
  service to `0.0.0.0` (LAN trust model, no auth on purpose — like the panel
  itself). Do not port-forward either without adding auth.
- The Google token is an authorized-user refresh token stored at
  `~/.config/family-calendar/google_token.json` (mode 600). Scope is
  read-only calendar.
- Deleting an event in Google retracts it on the next sync; deleting a row by
  hand (`DELETE FROM cal_events`) is *also* safe — both backends convert hard
  deletes into tombstones.
- Regenerating a tile: `family-calendar pics --force --key ev_<hash>` (the
  store re-stamps the events using it, so displays re-fetch).

## License

MIT — see [LICENSE](LICENSE). Ported from pondycrane/LMAO; the RoboDog
firmware keeps its upstream README for the bench details (power, capture,
NVS caveats).
