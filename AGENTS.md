# PreRollarr – Agent Instructions

## Project Overview

PreRollarr is a Python service (`main.py`) that periodically updates the Plex pre-roll setting based on date-driven event rules. It runs as a long-lived Docker container combining a background polling loop with a Waitress-served Flask web UI (`templates/index.html`) for managing events.

## Architecture & Data Flow

```
           ┌─────────── Flask Web UI (port 7919) ───────────┐
           │  GET /api/health, /api/config, /api/folders     │
           │  GET /api/media, /api/plex-status               │
           │  POST /api/sync, POST /api/test-plex            │
           │  POST/PUT/DELETE /api/events (+ toggle/move)    │
           │  POST /api/events/reorder, /sort-by-priority    │
           │  PUT /api/always                                │
           │  reads & writes config.yaml (under config_lock) │
           └─────────────────────────────────────────────────┘
                              ↕ config.yaml
┌─ Polling Thread (background, daemon) ─────────────────────────────┐
│ load_config() → _resolve_active_state() → get_plex_mapped_files() │
│                                        → update_plex_preroll()    │
└───────────────────────────────────────────────────────────────────┘
```

1. **Config resolution (`resolve_config_path`)**: Checks `CONFIG_PATH` env → `/app/config.yaml` (if file) → `/config/config.yaml` (if `/config` dir exists, auto-copying `fallback_config.yaml` if absent) → `fallback_config.yaml`.
2. **Thread-safe config I/O (`load_config` / `save_config`)**: Protected by `config_lock` (`threading.RLock()`). `save_config` writes atomically via temp file + `os.replace`, falling back to direct write on `EBUSY`/`EXDEV` (single-file bind mounts).
3. **Event matching (`_resolve_active_state`)**: Collects all enabled matching events for `today` (skipping `enabled: false`), supporting recurring (`YYYY-MM-DD`), one-time (`2026-MM-DD`), cross-year ranges (`start_date > end_date`), leap-year clamping (`YYYY-02-29`), and movable holidays (`holiday` + `offset_start`/`offset_end`). Sorts by `(-priority, list_index)` and picks the first match that yields video files, falling back to `config['always'][0]` when needed.
4. **Path mapping & filtering (`get_mapped_media_entries` / `get_plex_mapped_files`)**: Validates patterns stay inside `root_path` (`_is_safe_subpath`), filters out hidden files and non-video extensions (`VIDEO_EXTENSIONS`), sorts entries deterministically, and rewrites prefixes via `os.path.relpath` to `plex_path`.
5. **Plex API (`update_plex_preroll`, `test_plex_connection`, `get_plex_current_preroll`)**: `PUT /:/prefs?CinemaTrailersPrerollID=<joined paths>`, `GET /`, and `GET /:/prefs` with `X-Plex-Token` header, configurable `PLEX_TIMEOUT` and `PLEX_VERIFY_SSL`. Joins paths with `;` for `random` mode or `,` for `sequential` mode. Scheduled updates (`force=False`) skip redundant PUTs when the resolved string is unchanged.
6. **Polling loop (`main`)**: Runs in a daemon thread. `UPDATES_PER_DAY` env var controls frequency (min 60s), and `_seconds_until_next_run()` aligns sleeps to midnight (+5s) for punctual date transitions.
7. **Auth & Web UI (`_check_basic_auth`, `start_web`)**: Optional HTTP Basic Auth via `AUTH_USER`/`AUTH_PASS` (exempting `/api/health`). Served by Waitress (`waitress.serve`) on `WEB_PORT` (default `7919`). Single-page vanilla HTML/CSS/JS in `templates/index.html`, no build step. Dynamic container UID/GID handling lives in `entrypoint.sh` (`PUID`/`PGID`).

## Web UI & API Routes

- **Endpoint**: `http://localhost:7919` — manages events, default pre-rolls, playback modes, and manual Plex sync/test
- **API routes** (all in `main.py`):
  - `GET /api/health` — container healthcheck (`{"status": "ok"}`)
  - `GET /api/config` — enriched events (`enabled`, `mode`, `priority`, `file_count`, `files`, `holiday`, `resolved_start_date`, `resolved_end_date`, `recurring`, `overlapped_by`, `completely_shadowed`), default config, `holidays` metadata, active state, and `sync_state`
  - `GET /api/folders` — subdirectories up to 2 levels deep under `root_path` + video counts
  - `GET /api/media?path=<rel_path>` — streams a validated video file (`conditional=True`) for browser preview
  - `GET /api/plex-status` — compares Plex `CinemaTrailersPrerollID` against expected active value (`in_sync`)
  - `POST /api/sync` — immediately trigger `update_prerolls()`
  - `POST /api/test-plex` — test Plex server connectivity and token
  - `POST /api/events` — add event
  - `PUT /api/events/<index>` — update event
  - `POST /api/events/<index>/toggle` — pause/enable event
  - `DELETE /api/events/<index>` — delete event
  - `POST /api/events/<index>/move` — move event up/down
  - `POST /api/events/reorder` — drag-and-drop reorder (`from`, `to`)
  - `POST /api/events/sort-by-priority` — stably sort events by descending `priority`
  - `PUT /api/always` — update default patterns and mode

## Configuration Schema (`fallback_config.yaml`)

```yaml
plex:
  url: http://HOST:32400    # overridden by PLEX_URL env
  token: TOKEN              # overridden by PLEX_TOKEN env

paths:
  root_path: /local-preroll # container-local path to video files
  plex_path: /path/in/plex  # overridden by PLEX_PATH env; how Plex sees same files

always:
  - name: "Default"
    mode: random            # 'random' (;) or 'sequential' (,)
    patterns: ["/"]         # falls back when no event matches

events:
  - name: "Christmas"
    start_date: YYYY-12-01  # YYYY is replaced with current year at runtime
    end_date:   YYYY-12-30
    mode: random            # optional, defaults to 'random'
    priority: 0             # optional int (-1000..1000), defaults to 0
    enabled: true           # optional, defaults to true
    patterns: ["/xmas"]
```

`YYYY` in dates is a literal placeholder string — keep this convention for backwards compatibility.

## Environment Variables

| Variable | Default | Purpose |
|---|---|---|
| `PLEX_URL` | from config | Overrides `plex.url` in config |
| `PLEX_TOKEN` | from config | Overrides `plex.token` in config |
| `PLEX_PATH` | from config | Overrides `paths.plex_path` |
| `UPDATES_PER_DAY` | `4` | Updates per 24h (min interval 60s) |
| `WEB_PORT` | `7919` | Port for the Flask/Waitress web UI |
| `TZ` | `UTC` | Container timezone |
| `PLEX_VERIFY_SSL` | `true` | Set `false` to skip TLS verification |
| `PLEX_TIMEOUT` | `10` | HTTP request timeout in seconds |
| `LOG_LEVEL` | `INFO` | Logging level |
| `CONFIG_PATH` | auto | Explicit config file path |
| `PUID` / `PGID` | auto / `1000` | UID/GID applied by `entrypoint.sh` |
| `AUTH_USER` / `AUTH_PASS` | unset | Enables HTTP Basic Auth (exempting `/api/health`) |
| `PYTHONUNBUFFERED` | `1` | Required for live Docker logs |

## Local Development & Tests

```bash
pip3 install -r requirements.txt
python3 main.py
python3 -m unittest discover -s tests -v
```

Runtime dependencies are `PyYAML`, `requests`, `Flask`, and `waitress`. Tests use stdlib `unittest` + `unittest.mock` in `tests/test_prerollarr.py`.

## Key Patterns & Constraints

- All backend logic lives in `main.py`; keep it that way for simplicity.
- Event evaluation resolves overlaps by **highest `priority` first**, then **list order** as tie-breaker; `_analyze_overlaps()` surfaces partial overlap and `completely_shadowed` warnings in `/api/config` and the UI.
- `patterns` are relative to `root_path` and validated against path traversal via `_is_safe_subpath`.
- Plex expects `;`-separated paths for random playback and `,`-separated paths for sequential playback.
