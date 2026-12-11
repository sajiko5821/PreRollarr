<p align="center">
  <img src="prerollarr_logo.png" width="200" />
</p>

<h1 align="center">PreRollarr</h1>

[![Docker Image Version](https://img.shields.io/github/v/tag/sajiko5821/prerollarr?label=version&logo=docker&color=2496ED)](https://github.com/sajiko5821/prerollarr/pkgs/container/prerollarr)
[![Build Status](https://img.shields.io/github/actions/workflow/status/sajiko5821/prerollarr/docker-publish.yml?branch=main&label=build&logo=github)](https://github.com/sajiko5821/prerollarr/actions)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)

Automates the management of pre-roll videos in Plex. PreRollarr monitors seasonal events, automatically filters video files, and updates your Plex pre-roll settings on schedule or immediately via the built-in Web UI.

## Features

- 🎬 Automatic pre-roll management for Plex (filters video files automatically)
- 🌐 Built-in Web UI (`http://YOUR_HOST:7919`) with English & German (`EN`/`DE`) language switch
- 📅 Event-based pre-roll rotation: recurring (`YYYY-MM-DD`), one-time (`2026-06-14`), cross-year (`YYYY-12-31` → `YYYY-01-02`), and movable holidays (Easter, Good Friday, Ascension, Pentecost, Mother's Day, Thanksgiving, 1st Advent)
- 🔀 Event priority weighting (`priority`, higher number wins; list order breaks ties) with 12-month coverage timeline, drag & drop, ▲/▼ buttons, and overlap/shadowing warnings
- 🎲 Random (`;`) or ➡ Sequential (`,`) Plex playback mode per event and default
- ⏸️ Pause/enable events without deleting them
- 🎬 Built-in browser video preview player (`/api/media`)
- 🔄 Midnight-aligned polling (skipping redundant Plex PUTs), live Plex sync & drift verification, manual **Sync Now**, and **Test Plex**
- 🔐 Optional HTTP Basic Auth (`AUTH_USER` / `AUTH_PASS`)
- 🐳 Multi-arch Docker support (`amd64` / `arm64`) with `PUID`/`PGID` support and auto-initialized configuration

## Quick Start with Docker

### Prerequisites

- Docker & Docker Compose
- Plex Media Server running
- Your Plex authentication token

### 1. Get your Plex Token

[How to find your X-Plex-Token](https://support.plex.tv/articles/204059436-finding-an-authentication-token-x-plex-token/)

### 2. Edit `docker-compose.yml`

Update the environment variables with your Plex details and timezone:

```yaml
environment:
  - TZ=Europe/Berlin                               # Local timezone for date switches
  - PLEX_URL=http://YOUR_PLEX_IP:32400             # e.g., http://192.168.1.100:32400
  - PLEX_TOKEN=YOUR_PLEX_TOKEN                     # Your X-Plex-Token
  - PLEX_PATH=/path/in/plex                        # Where Plex sees the pre-rolls
  - UPDATES_PER_DAY=4                              # How often to update (e.g. 1, 2, 4, 6, 8, 12, 24)
```

### 3. Update volume mounts

Mount a persistent `./appdata` directory to `/config` (writable so the Web UI can save changes; `fallback_config.yaml` is copied automatically to `/config/config.yaml` on first start) and your pre-roll video directory to `/local-preroll`:

```yaml
volumes:
  - ./appdata:/config                              # Persistent config directory (auto-creates config.yaml)
  - /your/local/preroll/path:/local-preroll:ro     # Path to your pre-roll videos
```

> Legacy single-file mounts (`./appdata/config.yaml:/app/config.yaml`) continue to work as long as the host file exists and is writable.

### 4. Start the container and check logs

```bash
docker compose up -d

docker compose logs -f PreRollarr
```

### 5. Open the Web UI

Open `http://YOUR_HOST:7919` in your browser to manage events, reorder priority, preview active pre-roll files, test your Plex connection, or trigger an immediate sync.

## Environment Variables

| Variable | Default | Purpose |
|---|---|---|
| `PLEX_URL` | from config | Overrides `plex.url` |
| `PLEX_TOKEN` | from config | Overrides `plex.token` |
| `PLEX_PATH` | from config | Overrides `paths.plex_path` |
| `UPDATES_PER_DAY` | `4` | Sync runs per 24h (minimum interval 60s) |
| `WEB_PORT` | `7919` | Port for the Web UI |
| `TZ` | `UTC` | Container timezone for event date matching |
| `PLEX_VERIFY_SSL` | `true` | Set to `false` for self-signed HTTPS Plex certificates |
| `PLEX_TIMEOUT` | `10` | HTTP request timeout in seconds for Plex API calls |
| `LOG_LEVEL` | `INFO` | Python logging level (`DEBUG`, `INFO`, `WARNING`, `ERROR`) |
| `CONFIG_PATH` | auto | Explicit path to `config.yaml` |
| `PUID` / `PGID` | auto / `1000` | User/group ID for container file permissions |
| `AUTH_USER` / `AUTH_PASS` | unset | Enables HTTP Basic Auth on Web UI & API (`/api/health` stays open) |

## Configuration

### `config.yaml`

You can manage events either in the Web UI or directly in `config.yaml` (see [fallback_config.yaml](fallback_config.yaml) for a complete template):

```yaml
plex:
  url: http://YOUR_PLEX_IP:32400          # Optional, overridden by PLEX_URL
  token: YOUR_PLEX_TOKEN                  # Optional, overridden by PLEX_TOKEN

paths:
  root_path: /local-preroll               # Inside container
  plex_path: /path/in/plex                # How Plex sees the same directory

always:
  - name: "Default"
    mode: random                          # 'random' (;) or 'sequential' (,)
    patterns:
      - "/"                               # Default pre-rolls

events:
  - name: "New Year"
    start_date: YYYY-12-31                # Cross-year ranges are supported
    end_date: YYYY-01-02
    mode: random
    priority: 10                          # Higher priority wins on overlapping dates (default: 0)
    enabled: true
    patterns:
      - "/silvester"
  - name: "Easter"
    holiday: easter                       # Movable holiday (easter, good_friday, ascension, pentecost, mothers_day, thanksgiving_us, advent_1)
    offset_start: -7                      # Days relative to holiday
    offset_end: 1
    mode: random
    priority: 0
    enabled: true
    patterns:
      - "/easter"
  - name: "Christmas"
    start_date: YYYY-12-01
    end_date: YYYY-12-30
    mode: sequential
    priority: 0
    enabled: true
    patterns:
      - "/xmas"
```

## Local Development

### Requirements

- Python 3.11+
- `PyYAML`
- `requests`
- `Flask`
- `waitress`

### Installation & Run

```bash
pip3 install -r requirements.txt
python3 main.py
```

### Running Tests

```bash
python3 -m unittest discover -s tests -v
```

## Troubleshooting

### No logs appearing

Make sure `PYTHONUNBUFFERED=1` is set in `docker-compose.yml`.

### Pre-rolls not updating

1. Check logs: `docker compose logs PreRollarr`
2. Use the **Test Plex** and **Sync Now** buttons in the Web UI
3. Verify `PLEX_URL` and `PLEX_TOKEN` are correct
4. Verify `PLEX_PATH` matches your Plex library path
5. Ensure supported video files (`.mp4`, `.mkv`, `.mov`, `.m4v`, `.avi`, `.webm`, etc.) exist in the mounted volume

### Permission denied errors

Use `PUID` and `PGID` in `docker-compose.yml` to match the owner of your host `./appdata` directory (or let `entrypoint.sh` auto-detect it). Ensure your pre-roll directory is readable.

## License

MIT
