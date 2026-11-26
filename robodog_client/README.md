# robodog_client

Native **ESP-IDF** firmware for the **RoboDog** family-calendar display:
a Waveshare **ESP32-S3** dev board driving the Waveshare **RLCD-4.2**
(**ST7305**, 400×300 reflective 1-bit B&W LCD).  No RNS/LXMF here: the device
reads the family calendar over the server's **framed-TCP calendar service
(:4247)** and renders it in 1-bit B&W on the ST7305.

```
┌─ the family-calendar server (framed-TCP calendar read, :4247) ─────────┐
│  [u32 BE len][CalendarRequest] -> [u32 BE len][Bundle]  │
└──────────────────────────────────────────────────────────┘
            ▲ plain lwIP socket, one request/reply per sync
ESP32-S3 ───┘   → decode → merge δ into NVS cache → render ST7305
                → hold the frame ~60 min (light sleep; redraw on a new minute) → repeat
```

**Power.** The hold is not an active spin. `esp_pm_configure()` runs DFS at
80/40 MHz, and the hold loop calls `esp_light_sleep_start()` **explicitly** for
each tick when no USB host is attached, so the board sits at ~1 mA instead of
~40-80 mA between syncs (WiFi is stopped for the hold; the panel is fed from the
board rail and keeps its GRAM, so the picture stays up). Automatic light sleep
(`CONFIG_FREERTOS_USE_TICKLESS_IDLE`) is deliberately **off**: USB-Serial/JTAG
cannot survive light sleep, and the idle task would sleep during the boot dump
before the host had enumerated, which tore down the CDC interface permanently
(the board then stops enumerating until a power cycle — observed on the bench).
Sleeping explicitly only after `usb_serial_jtag_is_connected()` says "no host"
keeps the capture/console path safe. The RD_SHOT dump is likewise gated on a
host being attached: on battery it is skipped, which removes ~31 KB of console
traffic per render. **Caveat:** on battery the USB console is unavailable while
the panel sleeps (the USB-JTAG peripheral is off across light sleep); attach USB
before powering/resetting the board to capture. See `main/config.h`
(`RD_SYNC_INTERVAL_SECONDS`, `RD_CLOCK_TICK_MS`, `RD_PM_MAX_FREQ_MHZ`) and
`build.sh`'s stale-`sdkconfig` guard.

**Transport decision.** An earlier build spoke a hand-rolled HTTP/2 + gRPC
client for the gRPC `GetCalendar` on `:50051`.  That bought nothing for one
unary RPC and could not decode response HEADERS, so a non-zero `grpc-status`
was indistinguishable from an empty reply; any proxy or server-side HTTP/2
change would have broken it silently.  The framed-TCP service carries the same
protobuf messages with a 4-byte length prefix, and the server assembles the
reply with the SAME shared helper as the gRPC and LXMF paths
(`lma_core/calendar_bundle.build_bundle`) — so the transports cannot drift
(the old TCP copy had no full-fetch tombstone filter and never attached
`pic_data`).

## Board & wiring

Board: Waveshare **ESP32-S3-DevKitC-1 (N16R8)**-class module (no hardware
bring-up was done for this code yet — first-run validation required, see
below).  LCD: Waveshare **4.2" E-Ink-style RLCD (ST7305)**, driven over a
single SPI bus.

| Signal | GPIO | Notes |
|--------|------|-------|
| MOSI   | 12   | SPI data in |
| SCK    | 11   | SPI clock   |
| DC     | 5    | data/command |
| CS     | 40   | chip select  |
| RST    | 41   | hardware reset |
| TE     | 6    | tearing-effect (not used by the driver) |

Pins are defined once in `main/config.h` (`RD_*_PIN`).

## Build & flash

Requires an ESP-IDF install (`idf.py` on `PATH`) — **ESP-IDF ≥ 5.1** (the
driver uses the `esp_sntp` component and 5.x WiFi APIs; the reference
sdkconfig.defaults from the Waveshare example was generated on 5.5.1).  From
this directory:

```sh
idf.py set-target esp32s3
idf.py build
idf.py flash monitor        # attach a serial monitor, e.g. /dev/ttyACM0
```

The project expects 16 MB flash / 8 MB octal PSRAM
(`sdkconfig.defaults`); the custom partition table allocates an 8M app
partition (`partitions.csv`).  The vendored `u8g2` and `u8g2_st7305`
components under `components/` are third-party and copied verbatim.

**Configuration** — bake WiFi / server before flashing by editing
`main/config.h`, or leave `RD_WIFI_SSID_DEFAULT`/`RD_WIFI_PASS_DEFAULT` empty
and set them once at runtime in NVS:

| NVS key (`robodog` namespace) | Purpose |
|---|---|
| `wifi_ssid`  (string) | STA SSID (fallback: `RD_WIFI_SSID_DEFAULT`) |
| `wifi_pass`  (string) | STA passphrase (fallback: `RD_WIFI_PASS_DEFAULT`) |
| `server_host`(string) | the family-calendar server host/IP (fallback: `RD_SERVER_HOST_DEFAULT`, `192.168.1.50`) |
| `kid_name`   (string) | Per-board kid assignment (fallback: `RD_KID_NAME_DEFAULT`, `""` = family).  Non-empty → kid-dedicated panel: the request carries `participant=<kid>`, the server returns only that kid's events, and the header shows the kid name LEFT + live clock RIGHT.  Set at flash time with `--kid-name` — see below. |

The NVS key names have ONE definition (`main/rd_store.h`), shared with the
flash scripts.  Other knobs (`RD_CAL_TCP_PORT`, `RD_SYNC_INTERVAL_SECONDS`,
`RD_SNTP_SERVER`, `RD_TCP_CONNECT_TIMEOUT_MS`/`RD_TCP_READ_TIMEOUT_MS`,
`RD_WDT_TIMEOUT_S`) are build-time macros in `main/config.h`.

## Wire contract (implemented exactly)

Framed-TCP to `FC_SERVER_HOST:RD_CAL_TCP_PORT` (default `4247`, the server's
`FC_TCP_PORT` (config `server.tcp_port`); host is a LAN hostname, never an IP —
DHCP addresses move and silently strand the panel):

```
client -> server   [u32 BE length][CalendarRequest protobuf]
server -> client   [u32 BE length][CalendarBundle protobuf]
```

A 0-length request frame is the documented defaults (`calendar_id:"family"`,
`since_ms:0`).  Connect and read budgets are separate
(`RD_TCP_CONNECT_TIMEOUT_MS` for a non-blocking connect + `select`;
`RD_TCP_READ_TIMEOUT_MS` as both the per-recv socket timeout and a total
deadline), so a slow-drip server cannot stall a whole cycle, and a task
watchdog (`RD_WDT_TIMEOUT_S`, default 60 s) reboots a wedged board instead of
leaving a frozen panel.

- **Client → server** payload = serialized `CalendarRequest` protobuf
  (`calendar_id=1` string, `since_ms=2` varint u64, `max_events=3` varint u32,
  `participant=4` string — kid name, omitted when empty/family).
  A 0-length payload = the documented defaults `{calendar_id:"family",
  since_ms:0}` (no participant = family filter).
- **Server → client** payload = serialized `CalendarBundle` protobuf
  (`format=1` varint u32, `calendar_id=2` string, `events=3` repeated
  `CalEvent`, `watermark_ms=4` varint u64, `current=5` `Weather`).
- `CalEvent`: `uid=1` string, `title=2` string, `notes=3` string,
  `start_ms=4` varint u64, `end_ms=5` varint u64, `deleted=6` varint bool,
  `pic=7` string, `pic_data=8` bytes (1bpp **176×176** tile, 3872 B),
  `weather=9` `Weather`.  `pic_data` is served on the single headline event
  only; the decoder keeps ONE tile at bundle level (`pic_uid` binds it to its
  event) instead of a per-event 3872-byte slot.
- `Weather`: `temp_c10=1` **sint32** (zigzag; tenths of a degree Celsius, so
  −2.5 °C is `-25`) and `code=2` varint u32 (WMO 4677 weather code).
  `CalendarBundle.current` is the conditions now; `CalEvent.weather` is the
  forecast bucket containing that event's `start_ms`. **An absent `Weather`
  means "no forecast for this slot"** (weather disabled server-side, or an
  event past the 16-day hourly horizon) and the panel draws nothing — never
  a placeholder `0 °C`. `lma_proto` tracks this as `lma_weather_t.present`.

**Weather.** The panel prints the current conditions and the forecast at the
first event's start. Both ride this same reply (no extra request, no extra
connection): the server fills `CalendarBundle.current` and each
`CalEvent.weather` from Open-Meteo when `FC_WEATHER_LAT`/`FC_WEATHER_LON`
are set on the deployment. The device renders them with
`rd_weather.c` (host-tested by `rd_weather_selftest.c`): the wire carries
tenths of a degree Celsius, and the panel shows whole degrees Fahrenheit
(`44°F`) plus a short WMO label (`clear`, `partly cloudy`, `drizzle`, `snow
showers`, …). Weather is **never persisted**: `CalendarBundle.current` lives
in RAM only, so a boot render or an offline cycle never shows a stale reading.

Refresh cadence differs between the two slots, and it is worth knowing why:

- **`now`** is bundle-level, so it is NOT gated by the delta — it arrives on
  every reply, i.e. every `RD_SYNC_INTERVAL_SECONDS` (60 min).  The server's
  15-min cache means a sync triggers a fresh Open-Meteo fetch, so the on-screen
  reading is ~0-75 min old (typically 15-75).  The minute-tick redraw inside the
  hold loop only advances the header clock; the temperature does not change
  until the next sync.
- **The headline event's forecast** IS gated by the delta: a row only re-ships
  when its `updated_ms` moves.  The hourly sync/pics run (`family-calendar
  sync` + `family-calendar pics` via cron or a systemd timer) re-stamps every
  in-window row on each run, so an event's forecast advances hourly as its
  date approaches.  If that schedule is stopped, per-event weather freezes on
  the panel.

The device sends `since_ms = last watermark` (persisted in NVS), so the reply
is a small delta; it merges the delta into the NVS-persisted event cache
(union by `uid`, `deleted` tombstones remove), stores the new watermark, and
renders the merged set sorted by start time.  The tiny hand-rolled protobuf
codec is `main/lma_proto.c` (dependency-free — no malloc, no lwip — so it is
host-testable).

### Host self-test of the wire layer

```sh
cc -std=c11 -Wall -Wextra main/lma_proto_selftest.c main/lma_proto.c \
   -o /tmp/lma_selftest && /tmp/lma_selftest
```

`lma_proto_selftest.c` is host-only (defines its own `main`) and is not part
of the IDF build.

## Layout

```
robodog_client/
├── CMakeLists.txt            project() entry
├── sdkconfig.defaults        ESP32-S3: 16M flash, octal 8M PSRAM, wifi, PM
├── partitions.csv            roomy 8M factory app
├── components/
│   ├── u8g2/                 vendored u8g2 monochrome library (verbatim)
│   └── u8g2_st7305/          vendored Waveshare ST7305 driver (verbatim)
└── main/
    ├── main.c                app_main shim → robodog_app_main()
    ├── robodog.c             app loop: sync → merge → render → hold (WDT-armed)
    ├── lma_proto.c/.h        dependency-free protobuf codec (wire layer)
    ├── lma_proto_selftest.c  host-only self-test binary
    ├── config.h              pins, wifi/server/sync configuration
    ├── rd_store.c/.h         NVS config + schema-versioned event cache
    ├── rd_net.c/.h           WiFi + framed-TCP calendar transport
    ├── rd_render.c/.h        ST7305 render + RD_SHOT capture
    ├── rd_layout.c/.h        panel geometry + fit arithmetic (host-tested)
    ├── rd_clip_selftest.c    host-only clip/wrap test
    ├── rd_layout_selftest.c  host-only layout test
    └── CMakeLists.txt        component registration
```

## Status

Hardware-validated on the Waveshare RLCD-4.2 (built in the ESP-IDF Docker
image, flashed to `/dev/ttyACM0`, framed-TCP-synced live data, and the render
confirmed **pixel-exact** against the physical panel via `capture.py` — the
captured frame matched what the user sees on the RLCD exactly, orientation and
polarity included).  The header shows the live date once synced; rows are real
calendar events.

**Layout (400×300 landscape canvas).** Geometry lives in ONE block
(`main/rd_layout.h`) and is drawn at those positions only. One 4 px outer
margin, one right edge, **no rules**: bands are grouped by proximity and by the
face change (a full-width line would be the heaviest mark on the panel after
the tile and chops it into strips):

| Band | Content |
|---|---|
| header (baseline 22) | calendar identity LEFT (`Family`, or the kid name on a kid panel, first letter capitalised for display; clipped to the space the clock leaves) + live clock `Ddd YYYY-MM-DD HH:MM` RIGHT (weekday of the local civil day) |
| status (baseline 40) | `now` + **weather icon** (16×16) + `37°F` LEFT; state word + shape RIGHT — filled square `updated`, hollow square `stale`, crossed box `no wifi` |
| headline (top 52) | 176×176 served tile at x=4/y=52; right column (204 px): wrapped `helvB18` title block (4 lines), `HH:MM-HH:MM` range meta at baseline 200, the event's forecast as icon + `43°F` right-aligned at 222. **No served tile ⇒ the art slot is dropped and the headline takes the full width** (never a bare placeholder frame) |
| compact rows | `9x15B` rows from baseline 246, stride 16, up to 4 rows (headline + 4 = 5 events); the 6 px gap above them is six times the inter-row gap |

The condition is a **shape, not a word**: seven 16×16 icons drawn from u8g2
primitives (`wx_sun`, `wx_sun_cloud`, `wx_cloud`, `wx_fog`, `wx_rain`,
`wx_snow`, `wx_thunder` in `rd_render.c`), mapped from the WMO code by
`rd_weather_icon_kind` (sun 0/1, sun+cloud 2, cloud 3, fog 45/48, rain
51-67+80-82, snow 71-77+85/86, thunder 95/96/99). Intensity (drizzle vs rain,
light vs heavy snow) is not drawn — at 16 px it is a few pixels of noise; the
temperature carries the magnitude. An unmapped code draws **no icon** and still
prints the reading. The temperature text stays on both lines: a reading is the
primary element, only the long label is gone.

State is carried by word **and** shape on every frame (a synced panel says
`updated`, it does not stay silent), and empty/offline frames show waiting
words (`waiting for wifi` / `waiting for calendar` / `nothing upcoming`)
instead of a bare blank.

The number of title lines and compact rows is COMPUTED from the measured font
metrics (`rd_layout_title_lines` / `rd_layout_rows`, host-tested by
`rd_layout_selftest.c`), so a font or geometry change cannot silently push text
off the panel.

Still environment-dependent / worth a look on real air:
- **WiFi**: credentials are NVS/built-in (`wifi_ssid`/`wifi_pass`); the board
  is 2.4 GHz-only, so the AP must be 2.4 GHz and reachable from the node.
- **Frame/width tuning**: title clipping is measured under the active font
  (`rd_clip`), so a clipped title always fits its budget; adjust the bands in
  `rd_layout.h` and re-capture.
- **Per-board delta-safety**: the NVS event cache and watermark are owned by
  the kid the board last synced under (`wm_kid`).  Re-flashing with a
  different `--kid-name` (or set↔family) clears the cache on boot so a
  re-assigned board never shows the previous kid's cached rows in the
  pre-sync boot frame.

## Screenshot-driven validation (feature + state)

Every UI/data change is validated from the **panel pixels**, not a
re-render.  The capture hook is compiled into every build (it must confirm the
current production firmware's render — no separate opt-in build); it streams
the exact full-frame buffer after each render — for each frame it reconstructs
`panel_raw_portrait.png` (300×400 panel memory) and `panel_landscape.png` (the
400×300 logical screen: `U8G2_R1` is fixed, so the landscape view is one
deterministic rotation, not an OCR guess) so a change is verifiable
pixel-for-pixel.

```bash
# capture is built into every firmware — just build+flash normally:
bash ./build.sh
bash flash.sh --port /dev/ttyACM0

# Credentials come from the environment (or a local, gitignored
# main/local_secrets.h, which config.h does NOT include). They are written into
# the board's NVS at flash time — never compiled into the image:
FC_WIFI_SSID=... FC_WIFI_PASS=... \
  ./flash.sh -- --port /dev/ttyACM0

# --kid-name makes the board a kid-dedicated panel (one image, per-board NVS
# assignment):
FC_WIFI_SSID=... FC_WIFI_PASS=... \
  ./flash.sh -- --port /dev/ttyACM0 --kid-name alex
FC_WIFI_SSID=... FC_WIFI_PASS=... \
  ./flash.sh -- --port /dev/ttyACM1 --kid-name sam
#   --kid-name writes the board's NVS `kid_name` (robodog namespace) at 0x9000
#   (24 KB partition, generated by IDF nvs_partition_gen.py in the same Docker
#   image that builds); ``--kid-name ""`` writes the config WITHOUT kid_name
#   (clears a board back to family mode).
#   NVS wipe caveat: writing 0x9000 erases the WHOLE NVS partition (event cache
#   + any wifi/server keys).  The image therefore ALWAYS carries the
#   wifi_ssid/wifi_pass/server_host keys, so the board stays networked and the
#   calendar cache simply refetches.  Any NVS write requires credentials from
#   --wifi-ssid/--wifi-pass, FC_WIFI_SSID/FC_WIFI_PASS, or the local
#   main/local_secrets.h — with none the script refuses rather than flashing a
#   board that boots with no network.  No NVS flags at all leaves NVS untouched
#   (a local secrets file is a VALUE source, never a request to wipe)
#   (family mode via the pinned RD_KID_NAME_DEFAULT build default).

# capture: reset the board, then read frames; make --n/--timeout wide enough
# that WiFi connect + first calendar sync happen (sync landed ~40s post-boot here)
python3 capture.py --port /dev/ttyACM0 --reset --n 4 --timeout 100 --describe
#   shots/frameN.i1                raw 15200-byte u8g2 buffer (panel memory)
#   shots/panel_raw_portrait.png   panel-native 300×400
#   shots/panel_landscape.png      400×300 as seen in landscape
#   shots/frameN_analysis.txt      vision-model transcription (--describe)
```

**Reading the device state from the screenshot:**
- Header always draws its LEFT identity label (`family`, or the kid name on a
  kid panel) and the live `Ddd YYYY-MM-DD HH:MM` clock RIGHT once synced — clock
  present ⇒ WiFi up + TCP sync healthy.  (Before the first sync the label is
  drawn alone; there is no clock yet.)
- Status band RIGHT is the state channel, always drawn as word + shape:
  filled square `updated` (fresh), hollow square `stale` (last sync failed,
  showing the NVS cache), crossed box `no wifi` (not connected).
- `waiting for wifi` / `waiting for calendar` body text ⇒ no cached events and
  no fresh reply; `nothing upcoming` ⇒ the reply was fine but every event has
  already ended.
- Weather: the status band's LEFT shows `now` + an icon + `37°F` → the reply
  carried `CalendarBundle.current`; the headline event's forecast is the same
  icon + bare reading (`43°F`), right-aligned in the info column under its range
  meta, so it reads as part of the event block (title, when, weather then)
  rather than a second current reading. **Neither line is drawn** when the
  server sent no `Weather` (weather disabled / no sync yet), so a blank band is
  "no forecast", not "0°F".  The icon is a shape, so verify it by eye on the
  PNG; the readback only transcribes the temperature.
- Row set == Postgres/`CalendarBundle` output → data path live; a stale/different
  set means the cache is being shown (compare timestamps against the header).
- At most 5 event rows are drawn: the headline (176×176 picture, LEFT;
  word-wrapped `helvB18` title block + right-aligned `HH:MM-HH:MM` range meta
  beside it) plus up to 4 compact `9x15B` rows, each title-clipped left with a
  measured, right-aligned `HH:MM-HH:MM` range meta; a 6th+ visible event is
  dropped by design (`RD_MAX_EVENT_ROWS` in `rd_layout.h`) — a shorter row set
  is not a data-path error unless the state word (`stale`/`no wifi`) says
  otherwise.  Without a served tile the headline takes the full width, so the
  panel stays one coherent block instead of text beside an empty box.
- Non-today events prefix their right-hand meta with a day qualifier so the
  family panel reads unambiguously: `tomorrow` for the next civil day,
  `MM/DD` for a later day in the same civil year, `YYYY/MM/DD` for a later
  day in a different year; today's events show the bare time range. The
  qualifier is keyed off the event **start** civil day (see
  `rd_datetime.h`), and the header clock (`Ddd YYYY-MM-DD HH:MM`) is the "today"
  anchor — rows render range-only while the clock is still unset (pre-first
  sync).

**Validation loop after a change** (layout, status hints, row logic,
data path): build + flash normally (capture is compiled in), run the capture
command above, and read the state from `frameN_analysis.txt` + the PNGs.

**Vision readback (so the agent can reason):** `--describe` sends the
landscape frame to the same self-hosted vision model hermes uses —
any OpenAI-compatible vision endpoint (override with
`RD_VISION_BASE_URL` / `RD_VISION_MODEL`) — which transcribes the header clock
and every row.  The agent reads that transcription (e.g.
"2026-10-14 23:19 / Smoke test: Dinner 00:27 / …") instead of guessing from
the XML/model, so iteration is driven by what the panel really shows.

The raw buffer is the literal ST7305 payload (304×50 tiles = 300×400), so
there is no interpretation between "what the firmware drew" and "what you see".

