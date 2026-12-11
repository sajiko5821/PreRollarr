import calendar
import errno
import hmac
import logging
import os
import re
import shutil
import tempfile
import threading
import time
from datetime import date, datetime, timedelta

import requests
import yaml
from flask import Flask, jsonify, render_template, request as flask_request, send_file, send_file

# Configure logging
LOG_LEVEL_NAME = os.getenv('LOG_LEVEL', 'INFO').upper()
LOG_LEVEL = getattr(logging, LOG_LEVEL_NAME, logging.INFO)
logging.basicConfig(
    level=LOG_LEVEL,
    format='%(asctime)s [%(levelname)s] %(message)s',
)
logger = logging.getLogger('prerollarr')

app = Flask(__name__)

VIDEO_EXTENSIONS = {
    '.mp4', '.mkv', '.mov', '.m4v', '.avi', '.webm',
    '.wmv', '.ts', '.m2ts', '.mpg', '.mpeg', '.flv',
}
VALID_MODES = {'random', 'sequential'}
DATE_PATTERN = re.compile(r'^(YYYY|\d{4})-(\d{2})-(\d{2})$')
REF_LEAP_YEAR = 2024
MIN_PRIORITY = -1000
MAX_PRIORITY = 1000
MIN_HOLIDAY_OFFSET = -60
MAX_HOLIDAY_OFFSET = 60
HOLIDAY_RULES = {
    'easter': 'Easter Sunday',
    'good_friday': 'Good Friday',
    'ascension': 'Ascension / Father\'s Day (DE)',
    'pentecost': 'Pentecost Sunday',
    'mothers_day': 'Mother\'s Day',
    'thanksgiving_us': 'Thanksgiving (US)',
    'advent_1': '1st Advent',
}

config_lock = threading.RLock()
sync_state_lock = threading.Lock()
sync_state = {
    'last_sync': None,
    'last_success': None,
    'last_error': None,
    'last_pushed_preroll': None,
    'last_skipped': False,
    'active_event': None,
    'active_files': [],
    'active_mode': 'random',
    'fallback_reason': None,
}


def resolve_config_path():
    """Determine configuration file path and auto-initialize /config/config.yaml if needed."""
    env_path = os.getenv('CONFIG_PATH')
    if env_path:
        return env_path

    legacy_path = '/app/config.yaml'
    if os.path.isfile(legacy_path):
        return legacy_path
    if os.path.isdir(legacy_path):
        logger.error(
            "Found a directory at /app/config.yaml instead of a file. "
            "Docker creates a directory when a bind-mounted host file does not exist yet. "
            "Mount a directory to /config (e.g. ./appdata:/config) or create the host file first."
        )

    config_dir = '/config'
    dir_config_path = os.path.join(config_dir, 'config.yaml')
    if os.path.isdir(config_dir):
        if not os.path.exists(dir_config_path):
            fallback_src = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'fallback_config.yaml')
            if not os.path.exists(fallback_src):
                fallback_src = 'fallback_config.yaml'
            if os.path.isfile(fallback_src):
                try:
                    shutil.copyfile(fallback_src, dir_config_path)
                    logger.info("Initialized default config at %s from fallback_config.yaml", dir_config_path)
                except OSError as exc:
                    logger.warning("Could not initialize %s: %s", dir_config_path, exc)
        return dir_config_path

    return 'fallback_config.yaml'


CONFIG_PATH = resolve_config_path()


def load_config(config_path=None):
    """Load YAML configuration safely under lock."""
    target = CONFIG_PATH if config_path is None else config_path
    with config_lock:
        with open(target, 'r', encoding='utf-8') as f:
            return yaml.safe_load(f) or {}


def save_config(config, config_path=None):
    """Write the full config back to disk atomically (with bind-mount fallback)."""
    target = CONFIG_PATH if config_path is None else config_path
    target_dir = os.path.dirname(os.path.abspath(target)) or '.'
    with config_lock:
        os.makedirs(target_dir, exist_ok=True)
        tmp_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode='w',
                encoding='utf-8',
                dir=target_dir,
                prefix='.config_',
                suffix='.tmp',
                delete=False,
            ) as tmp_file:
                tmp_path = tmp_file.name
                yaml.dump(config, tmp_file, default_flow_style=False, allow_unicode=True, sort_keys=False)
            os.replace(tmp_path, target)
            tmp_path = None
        except OSError as exc:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
                tmp_path = None
            if exc.errno in (errno.EBUSY, errno.EXDEV):
                with open(target, 'w', encoding='utf-8') as f:
                    yaml.dump(config, f, default_flow_style=False, allow_unicode=True, sort_keys=False)
            else:
                raise


def _is_video_file(filename):
    """Return True if filename is a non-hidden supported video file."""
    if not filename or filename.startswith('.'):
        return False
    _, ext = os.path.splitext(filename)
    return ext.lower() in VIDEO_EXTENSIONS


def _is_safe_subpath(root_path, pattern):
    """Validate that pattern resolves inside root_path and return (is_safe, candidate, real_root)."""
    real_root = os.path.realpath(root_path)
    if not isinstance(pattern, str):
        return False, real_root, real_root
    rel = pattern.strip().lstrip('/')
    candidate = os.path.realpath(os.path.join(real_root, rel))
    is_safe = candidate == real_root or candidate.startswith(real_root + os.sep)
    return is_safe, candidate, real_root


def _map_to_plex_path(local_file_path, real_root, plex_path):
    """Rewrite a local file path under real_root to the corresponding plex_path."""
    rel_path = os.path.relpath(local_file_path, real_root)
    rel_posix = rel_path.replace(os.sep, '/')
    base_plex = (plex_path or '').rstrip('/')
    if not base_plex:
        return '/' + rel_posix
    return f"{base_plex}/{rel_posix}"


def get_mapped_media_entries(root_path, plex_path, patterns):
    """Discover video files matching patterns and return metadata dicts with plex_path and rel_path."""
    entries_out = []
    seen_plex = set()
    if not patterns:
        return entries_out

    for pattern in patterns:
        is_safe, candidate, real_root = _is_safe_subpath(root_path, pattern)
        if not is_safe:
            logger.warning("Skipping unsafe path pattern outside root_path: %r", pattern)
            continue

        if not os.path.exists(candidate):
            continue

        if os.path.isdir(candidate):
            try:
                entries = sorted(os.listdir(candidate))
            except OSError as exc:
                logger.warning("Unable to list directory %s: %s", candidate, exc)
                continue
            for item in entries:
                if not _is_video_file(item):
                    continue
                local_file_path = os.path.join(candidate, item)
                if os.path.isfile(local_file_path):
                    mapped = _map_to_plex_path(local_file_path, real_root, plex_path)
                    if mapped not in seen_plex:
                        seen_plex.add(mapped)
                        rel_posix = '/' + os.path.relpath(local_file_path, real_root).replace(os.sep, '/')
                        entries_out.append({
                            'name': item,
                            'rel_path': rel_posix,
                            'plex_path': mapped,
                        })
        elif os.path.isfile(candidate):
            base_name = os.path.basename(candidate)
            if _is_video_file(base_name):
                mapped = _map_to_plex_path(candidate, real_root, plex_path)
                if mapped not in seen_plex:
                    seen_plex.add(mapped)
                    rel_posix = '/' + os.path.relpath(candidate, real_root).replace(os.sep, '/')
                    entries_out.append({
                        'name': base_name,
                        'rel_path': rel_posix,
                        'plex_path': mapped,
                    })

    return entries_out


def get_plex_mapped_files(root_path, plex_path, patterns):
    """Discover video files matching patterns under root_path and map them to plex_path."""
    return [entry['plex_path'] for entry in get_mapped_media_entries(root_path, plex_path, patterns)]


def _is_valid_date_str(date_str):
    """Validate YYYY-MM-DD or explicit 4-digit year date string."""
    if not isinstance(date_str, str):
        return False
    match = DATE_PATTERN.match(date_str.strip())
    if not match:
        return False
    year_part, month_part, day_part = match.groups()
    year = REF_LEAP_YEAR if year_part == 'YYYY' else int(year_part)
    try:
        date(year, int(month_part), int(day_part))
        return True
    except ValueError:
        return False


def _parse_event_date(date_str, year):
    """Parse event date string for a specific year, clamping Feb 29 on non-leap years."""
    if not isinstance(date_str, str):
        raise ValueError(f"Invalid date type: {type(date_str).__name__}")
    clean = date_str.strip()
    match = DATE_PATTERN.match(clean)
    if not match:
        raise ValueError(f"Invalid date format: {date_str!r}")
    year_part, month_part, day_part = match.groups()
    resolved_year = year if year_part == 'YYYY' else int(year_part)
    month = int(month_part)
    day = int(day_part)
    if month == 2 and day == 29 and not calendar.isleap(resolved_year):
        day = 28
    return date(resolved_year, month, day)


def _is_date_in_range(today, start_str, end_str):
    """Check if today falls within [start_str, end_str], supporting cross-year ranges."""
    start_date = _parse_event_date(start_str, today.year)
    end_date = _parse_event_date(end_str, today.year)
    if start_date <= end_date:
        return start_date <= today <= end_date
    return today >= start_date or today <= end_date


def _date_intervals_in_ref_year(start_str, end_str, year=REF_LEAP_YEAR):
    """Return 1 or 2 (start, end) date intervals in the given year for overlap checks."""
    start_clean = (start_str or '').strip()
    end_clean = (end_str or '').strip()
    start_date = _parse_event_date(start_clean, year)
    end_date = _parse_event_date(end_clean, year)

    if not start_clean.startswith('YYYY-') and not end_clean.startswith('YYYY-'):
        year_start = date(year, 1, 1)
        year_end = date(year, 12, 31)
        clamped_start = max(start_date, year_start)
        clamped_end = min(end_date, year_end)
        return [(clamped_start, clamped_end)] if clamped_start <= clamped_end else []

    if start_date <= end_date:
        return [(start_date, end_date)]
    return [
        (start_date, date(year, 12, 31)),
        (date(year, 1, 1), end_date),
    ]


def _compute_easter_sunday(year):
    """Compute Gregorian Easter Sunday using the Anonymous Gregorian algorithm."""
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def _nth_weekday_of_month(year, month, weekday, n):
    """Return the n-th (1-based) occurrence of weekday (0=Mon..6=Sun) in the given month."""
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + (n - 1) * 7)


def _compute_holiday_date(holiday_key, year):
    """Resolve a movable holiday key to a concrete date in the given year."""
    if holiday_key == 'easter':
        return _compute_easter_sunday(year)
    if holiday_key == 'good_friday':
        return _compute_easter_sunday(year) - timedelta(days=2)
    if holiday_key == 'ascension':
        return _compute_easter_sunday(year) + timedelta(days=39)
    if holiday_key == 'pentecost':
        return _compute_easter_sunday(year) + timedelta(days=49)
    if holiday_key == 'mothers_day':
        return _nth_weekday_of_month(year, 5, 6, 2)
    if holiday_key == 'thanksgiving_us':
        return _nth_weekday_of_month(year, 11, 3, 4)
    if holiday_key == 'advent_1':
        dec24 = date(year, 12, 24)
        days_back = (dec24.weekday() + 1) % 7
        advent4 = dec24 - timedelta(days=days_back)
        return advent4 - timedelta(days=21)
    raise ValueError(f"Unknown holiday rule: {holiday_key!r}")


def _get_event_offset(event, key):
    if not isinstance(event, dict):
        return 0
    raw = event.get(key, 0)
    if isinstance(raw, bool) or not isinstance(raw, int):
        return 0
    return max(MIN_HOLIDAY_OFFSET, min(MAX_HOLIDAY_OFFSET, raw))


def _validate_offset(value, default=0):
    if value is None:
        return default, None
    if isinstance(value, bool) or not isinstance(value, int) or not (MIN_HOLIDAY_OFFSET <= value <= MAX_HOLIDAY_OFFSET):
        return None, f"Offset must be an integer between {MIN_HOLIDAY_OFFSET} and {MAX_HOLIDAY_OFFSET}."
    return value, None


def _resolve_event_date_range(event, year):
    """Return concrete (start_date, end_date) for an event in the given year."""
    holiday_key = event.get('holiday')
    if holiday_key:
        base = _compute_holiday_date(holiday_key, year)
        off_start = _get_event_offset(event, 'offset_start')
        off_end = _get_event_offset(event, 'offset_end')
        if off_start > off_end:
            raise ValueError("offset_start cannot be greater than offset_end")
        return base + timedelta(days=off_start), base + timedelta(days=off_end)

    return (
        _parse_event_date(event.get('start_date', ''), year),
        _parse_event_date(event.get('end_date', ''), year),
    )


def _is_event_active_on_date(event, target_date):
    """Check if an event (fixed, recurring, cross-year, or movable holiday) matches target_date."""
    if not isinstance(event, dict):
        return False
    if event.get('holiday'):
        for check_year in (target_date.year - 1, target_date.year, target_date.year + 1):
            start_d, end_d = _resolve_event_date_range(event, check_year)
            if start_d <= target_date <= end_d:
                return True
        return False
    return _is_date_in_range(target_date, event.get('start_date', ''), event.get('end_date', ''))


def _get_event_priority(event):
    """Safely extract integer priority for an event (defaults to 0)."""
    if not isinstance(event, dict):
        return 0
    raw = event.get('priority', 0)
    if isinstance(raw, bool) or not isinstance(raw, int):
        return 0
    return max(MIN_PRIORITY, min(MAX_PRIORITY, raw))


def _validate_priority(value, default=0):
    """Validate event priority integer within [MIN_PRIORITY, MAX_PRIORITY]."""
    if value is None:
        return default, None
    if isinstance(value, bool) or not isinstance(value, int) or not (MIN_PRIORITY <= value <= MAX_PRIORITY):
        return None, f"Priority must be an integer between {MIN_PRIORITY} and {MAX_PRIORITY}."
    return value, None


def _intervals_to_ordinal_set(intervals):
    """Expand list of (start_date, end_date) intervals to day ordinals."""
    days = set()
    for start_d, end_d in intervals:
        for ord_val in range(start_d.toordinal(), end_d.toordinal() + 1):
            days.add(ord_val)
    return days


def _event_ordinal_set_for_year(event, year):
    """Return the set of day ordinals within `year` where `event` is active."""
    if event.get('holiday'):
        year_start = date(year, 1, 1)
        year_end = date(year, 12, 31)
        intervals = []
        for check_year in (year - 1, year, year + 1):
            start_d, end_d = _resolve_event_date_range(event, check_year)
            clamped_start = max(start_d, year_start)
            clamped_end = min(end_d, year_end)
            if clamped_start <= clamped_end:
                intervals.append((clamped_start, clamped_end))
        return _intervals_to_ordinal_set(intervals)

    intervals = _date_intervals_in_ref_year(event.get('start_date', ''), event.get('end_date', ''), year=year)
    return _intervals_to_ordinal_set(intervals)


def _analyze_overlaps(events, ref_year=None):
    """Analyze priority-aware overlaps and complete shadowing for all events."""
    if ref_year is None:
        ref_year = datetime.now().year

    parsed_days = []
    priorities = []
    for ev in events:
        priorities.append(_get_event_priority(ev))
        if not isinstance(ev, dict) or ev.get('enabled', True) is False:
            parsed_days.append(None)
            continue
        try:
            parsed_days.append(_event_ordinal_set_for_year(ev, ref_year))
        except ValueError:
            parsed_days.append(None)

    results = []
    for i, ev in enumerate(events):
        days_i = parsed_days[i]
        if not days_i:
            results.append({'overlapped_by': [], 'completely_shadowed': False})
            continue

        prio_i = priorities[i]
        higher_matches = []
        covered_days = set()
        for j, days_j in enumerate(parsed_days):
            if j == i or not days_j:
                continue
            prio_j = priorities[j]
            if (prio_j > prio_i) or (prio_j == prio_i and j < i):
                shared = days_j & days_i
                if shared:
                    higher_matches.append((j, prio_j, events[j].get('name', f'Event {j + 1}')))
                    covered_days.update(shared)

        higher_matches.sort(key=lambda item: (-item[1], item[0]))
        results.append({
            'overlapped_by': [item[2] for item in higher_matches],
            'completely_shadowed': covered_days == days_i,
        })
    return results


def _find_overlapped_by(events):
    """Return list of higher-precedence overlapping event names per event index."""
    return [entry['overlapped_by'] for entry in _analyze_overlaps(events)]


def _get_default_patterns(config):
    always = config.get('always') or []
    if isinstance(always, list) and always and isinstance(always[0], dict):
        patterns = always[0].get('patterns')
        if isinstance(patterns, list) and patterns:
            return patterns
    return ['/']


def _get_default_mode(config):
    always = config.get('always') or []
    if isinstance(always, list) and always and isinstance(always[0], dict):
        mode = always[0].get('mode', 'random')
        if mode in VALID_MODES:
            return mode
    return 'random'


def _get_paths(config):
    paths_cfg = config.get('paths') or {}
    root_path = paths_cfg.get('root_path', '/local-preroll')
    plex_path = os.getenv('PLEX_PATH', paths_cfg.get('plex_path', '/tests/PreRoll'))
    return root_path, plex_path


def _get_plex_settings(config):
    plex_cfg = config.get('plex') or {}
    plex_url = os.getenv('PLEX_URL', plex_cfg.get('url', 'http://localhost:32400'))
    plex_url = (plex_url or '').strip().rstrip('/')
    plex_token = os.getenv('PLEX_TOKEN', plex_cfg.get('token', ''))
    verify_env = os.getenv('PLEX_VERIFY_SSL', 'true').strip().lower()
    verify_ssl = verify_env not in ('0', 'false', 'no')
    try:
        timeout = float(os.getenv('PLEX_TIMEOUT', '10'))
        if timeout <= 0:
            timeout = 10.0
    except ValueError:
        timeout = 10.0
    return plex_url, plex_token, verify_ssl, timeout


def _resolve_active_state(config, today=None):
    """Resolve the active event/default by priority then list order, plus fallback reason."""
    if today is None:
        today = datetime.now().date()

    root_path, plex_path = _get_paths(config)
    default_patterns = _get_default_patterns(config)
    default_mode = _get_default_mode(config)

    matched_candidates = []
    for i, event in enumerate(config.get('events') or []):
        if not isinstance(event, dict) or event.get('enabled', True) is False:
            continue
        try:
            matched = _is_event_active_on_date(event, today)
        except ValueError as exc:
            logger.warning("Skipping event %r due to invalid date: %s", event.get('name'), exc)
            continue
        if matched:
            matched_candidates.append((i, _get_event_priority(event), event))

    matched_candidates.sort(key=lambda item: (-item[1], item[0]))

    if matched_candidates:
        top_matched_idx = matched_candidates[0][0]
        top_matched_name = matched_candidates[0][2].get('name', f'Event {top_matched_idx + 1}')
        skipped_empty = []

        for idx, prio, event in matched_candidates:
            event_name = event.get('name', f'Event {idx + 1}')
            event_mode = event.get('mode', 'random')
            if event_mode not in VALID_MODES:
                event_mode = 'random'
            media_entries = get_mapped_media_entries(root_path, plex_path, event.get('patterns', []))
            if media_entries:
                reason = None
                if skipped_empty:
                    skipped_str = ', '.join(f"'{n}'" for n in skipped_empty)
                    reason = f"Event {skipped_str} matched by date, but no video files were found; using '{event_name}'."
                return {
                    'active_index': idx,
                    'date_matched_index': top_matched_idx,
                    'event_name': event_name,
                    'mode': event_mode,
                    'priority': prio,
                    'files': [m['plex_path'] for m in media_entries],
                    'media': media_entries,
                    'fallback_reason': reason,
                }
            skipped_empty.append(event_name)

        default_media = get_mapped_media_entries(root_path, plex_path, default_patterns)
        reason = f"Event '{top_matched_name}' matched by date, but no video files were found; falling back to Default."
        return {
            'active_index': -1,
            'date_matched_index': top_matched_idx,
            'event_name': 'Default',
            'mode': default_mode,
            'priority': 0,
            'files': [m['plex_path'] for m in default_media],
            'media': default_media,
            'fallback_reason': reason,
        }

    default_media = get_mapped_media_entries(root_path, plex_path, default_patterns)
    return {
        'active_index': -1,
        'date_matched_index': -1,
        'event_name': 'Default',
        'mode': default_mode,
        'priority': 0,
        'files': [m['plex_path'] for m in default_media],
        'media': default_media,
        'fallback_reason': None,
    }


def _record_sync_state(success, error, state, pushed_preroll=None, skipped=False):
    with sync_state_lock:
        sync_state['last_sync'] = datetime.now().isoformat(timespec='seconds')
        sync_state['last_success'] = success
        sync_state['last_error'] = error
        sync_state['last_skipped'] = skipped
        if success and pushed_preroll is not None:
            sync_state['last_pushed_preroll'] = pushed_preroll
        sync_state['active_event'] = state['event_name']
        sync_state['active_files'] = list(state['files'])
        sync_state['active_mode'] = state['mode']
        sync_state['fallback_reason'] = state['fallback_reason']


def _get_sync_state_snapshot():
    with sync_state_lock:
        return {
            'last_sync': sync_state['last_sync'],
            'last_success': sync_state['last_success'],
            'last_error': sync_state['last_error'],
            'last_skipped': sync_state['last_skipped'],
            'active_event': sync_state['active_event'],
            'active_files': list(sync_state['active_files']),
            'active_mode': sync_state['active_mode'],
            'fallback_reason': sync_state['fallback_reason'],
        }


def update_plex_preroll(server_url, token, preroll_string, verify_ssl=True, timeout=10.0):
    """Send PUT request to Plex to update CinemaTrailersPrerollID."""
    if not server_url:
        return False, "Plex URL is not configured."

    endpoint = f"{server_url.rstrip('/')}/:/prefs"
    params = {'CinemaTrailersPrerollID': preroll_string}
    headers = {'X-Plex-Token': token or ''}

    try:
        response = requests.put(
            endpoint,
            params=params,
            headers=headers,
            timeout=timeout,
            verify=verify_ssl,
        )
        if response.status_code == 200:
            logger.info("Successfully updated Plex Pre-Roll settings.")
            return True, None
        error_msg = f"Plex returned HTTP {response.status_code}: {response.text[:200]}"
        logger.error("Failed to update Plex Pre-Roll settings. %s", error_msg)
        return False, error_msg
    except requests.RequestException as exc:
        error_msg = f"Connection error: {exc}"
        logger.error("Error updating Plex Pre-Roll settings: %s", exc)
        return False, error_msg


def test_plex_connection():
    """Verify connectivity and authentication with the configured Plex server."""
    config = load_config()
    plex_url, plex_token, verify_ssl, timeout = _get_plex_settings(config)
    if not plex_url:
        return {'ok': False, 'error': 'Plex URL is not configured.'}

    headers = {
        'X-Plex-Token': plex_token or '',
        'Accept': 'application/json',
    }
    try:
        response = requests.get(
            f"{plex_url}/",
            headers=headers,
            timeout=timeout,
            verify=verify_ssl,
        )
        if response.status_code == 200:
            server_name = 'Plex Media Server'
            try:
                payload = response.json()
                server_name = payload.get('MediaContainer', {}).get('friendlyName') or server_name
            except ValueError:
                pass
            return {'ok': True, 'server_name': server_name}
        if response.status_code == 401:
            return {'ok': False, 'error': 'Unauthorized (invalid X-Plex-Token).'}
        return {'ok': False, 'error': f"HTTP {response.status_code}"}
    except requests.RequestException as exc:
        return {'ok': False, 'error': str(exc)}


def get_plex_current_preroll(server_url, token, verify_ssl=True, timeout=10.0):
    """Fetch current CinemaTrailersPrerollID value from Plex preferences."""
    if not server_url:
        return {'ok': False, 'error': 'Plex URL is not configured.'}

    headers = {
        'X-Plex-Token': token or '',
        'Accept': 'application/json',
    }
    try:
        response = requests.get(
            f"{server_url.rstrip('/')}/:/prefs",
            headers=headers,
            timeout=timeout,
            verify=verify_ssl,
        )
        if response.status_code == 200:
            try:
                payload = response.json()
            except ValueError:
                return {'ok': False, 'error': 'Invalid JSON response from Plex.'}
            settings = payload.get('MediaContainer', {}).get('Setting', [])
            if isinstance(settings, dict):
                settings = [settings]
            for item in settings:
                if isinstance(item, dict) and item.get('id') == 'CinemaTrailersPrerollID':
                    return {'ok': True, 'value': item.get('value') or ''}
            return {'ok': True, 'value': ''}
        if response.status_code == 401:
            return {'ok': False, 'error': 'Unauthorized (invalid X-Plex-Token).'}
        return {'ok': False, 'error': f"HTTP {response.status_code}"}
    except requests.RequestException as exc:
        return {'ok': False, 'error': str(exc)}


def update_prerolls(force=True):
    """Resolve active event/files and push updated pre-roll string to Plex."""
    config = load_config()
    plex_url, plex_token, verify_ssl, timeout = _get_plex_settings(config)
    state = _resolve_active_state(config)

    if state['fallback_reason']:
        logger.warning("%s", state['fallback_reason'])

    files = state['files']
    if not files:
        error_msg = "No video files found for active event or default patterns."
        logger.warning("[%s] %s Skipping update.", state['event_name'], error_msg)
        _record_sync_state(False, error_msg, state, skipped=False)
        return {
            'ok': False,
            'error': error_msg,
            'skipped': False,
            'event': state['event_name'],
            'files_count': 0,
            'files': [],
            'mode': state['mode'],
            'fallback_reason': state['fallback_reason'],
        }

    separator = ',' if state['mode'] == 'sequential' else ';'
    preroll_string = separator.join(files)

    if not force:
        with sync_state_lock:
            unchanged = (
                sync_state['last_success'] is True
                and sync_state['last_pushed_preroll'] == preroll_string
            )
        if unchanged:
            logger.info(
                "[%s] Pre-rolls unchanged (%d file(s)); skipping Plex PUT.",
                state['event_name'],
                len(files),
            )
            _record_sync_state(True, None, state, pushed_preroll=preroll_string, skipped=True)
            return {
                'ok': True,
                'error': None,
                'skipped': True,
                'event': state['event_name'],
                'files_count': len(files),
                'files': files,
                'mode': state['mode'],
                'fallback_reason': state['fallback_reason'],
            }

    logger.info(
        "[%s] Setting Pre-rolls (%s, %d file(s)): %s",
        state['event_name'],
        state['mode'],
        len(files),
        preroll_string,
    )

    ok, error = update_plex_preroll(
        plex_url,
        plex_token,
        preroll_string,
        verify_ssl=verify_ssl,
        timeout=timeout,
    )
    _record_sync_state(ok, error, state, pushed_preroll=preroll_string if ok else None, skipped=False)
    return {
        'ok': ok,
        'error': error,
        'skipped': False,
        'event': state['event_name'],
        'files_count': len(files),
        'files': files,
        'mode': state['mode'],
        'fallback_reason': state['fallback_reason'],
    }


def _seconds_until_next_run(interval_seconds, now=None):
    """Sleep at most until the next midnight (+5s) so date transitions happen on time."""
    if now is None:
        now = datetime.now()
    next_midnight = datetime(now.year, now.month, now.day) + timedelta(days=1, seconds=5)
    until_midnight = (next_midnight - now).total_seconds()
    return max(5.0, min(float(interval_seconds), until_midnight))


def main():
    """Main polling loop - runs the update at configured intervals and midnight."""
    raw_updates = os.getenv('UPDATES_PER_DAY', '4')
    try:
        updates_per_day = int(raw_updates)
        if updates_per_day <= 0:
            raise ValueError("must be positive")
    except ValueError:
        logger.warning("Invalid UPDATES_PER_DAY=%r; falling back to 4.", raw_updates)
        updates_per_day = 4

    interval_seconds = max(60, (24 * 3600) // updates_per_day)

    logger.info("PreRollarr started. Config: %s", CONFIG_PATH)
    logger.info("Will update %d time(s) per day (every %d seconds, midnight-aligned)", updates_per_day, interval_seconds)

    while True:
        try:
            update_prerolls(force=False)
        except Exception as exc:
            logger.exception("Error during scheduled update: %s", exc)

        time.sleep(_seconds_until_next_run(interval_seconds))


# ——— Flask Web UI ———

def _get_active_index():
    """Return the index of the currently active event (with files), or -1 if Default is active."""
    config = load_config()
    return _resolve_active_state(config)['active_index']


def _validate_patterns(patterns, root_path):
    """Validate and normalize pattern list, rejecting path traversal outside root_path."""
    if not isinstance(patterns, list) or len(patterns) == 0:
        return None, "At least one folder pattern is required."

    normalized = []
    for raw in patterns:
        if not isinstance(raw, str) or not raw.strip():
            return None, "Folder patterns must be non-empty strings."
        cleaned = '/' + raw.strip().lstrip('/')
        if cleaned != '/' and cleaned.endswith('/'):
            cleaned = cleaned.rstrip('/')
        is_safe, _, _ = _is_safe_subpath(root_path, cleaned)
        if not is_safe:
            return None, f"Invalid folder path (outside root_path): {raw}"
        if cleaned not in normalized:
            normalized.append(cleaned)
    return normalized, None


def _validate_mode(mode, default='random'):
    if mode is None:
        return default, None
    if mode not in VALID_MODES:
        return None, "Invalid mode. Must be 'random' or 'sequential'."
    return mode, None


@app.before_request
def _check_basic_auth():
    """Enforce optional HTTP Basic Auth when AUTH_USER and AUTH_PASS are set."""
    auth_user = os.getenv('AUTH_USER', '')
    auth_pass = os.getenv('AUTH_PASS', '')
    if not (auth_user and auth_pass):
        return None
    if flask_request.path == '/api/health':
        return None

    auth = flask_request.authorization
    if (
        auth is None
        or not hmac.compare_digest(auth.username or '', auth_user)
        or not hmac.compare_digest(auth.password or '', auth_pass)
    ):
        return (
            'Authentication required',
            401,
            {'WWW-Authenticate': 'Basic realm="PreRollarr"'},
        )
    return None


@app.route('/')
def web_index():
    return render_template('index.html')


@app.route('/logo.png')
@app.route('/favicon.ico')
def web_logo():
    logo_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'prerollarr_logo.png')
    if not os.path.isfile(logo_path):
        return jsonify({'error': 'Logo not found.'}), 404
    return send_file(logo_path, mimetype='image/png')


@app.route('/api/health')
def api_health():
    return jsonify({'status': 'ok'})


@app.route('/api/media')
def api_media():
    """Stream a validated video file under root_path for browser preview."""
    rel_path = flask_request.args.get('path', '')
    if not rel_path:
        return jsonify({'error': 'Missing path parameter.'}), 400

    config = load_config()
    root_path, _ = _get_paths(config)
    is_safe, candidate, _ = _is_safe_subpath(root_path, rel_path)
    if not is_safe:
        return jsonify({'error': 'Invalid media path.'}), 400
    if not os.path.isfile(candidate) or not _is_video_file(os.path.basename(candidate)):
        return jsonify({'error': 'Video file not found.'}), 404

    return send_file(candidate, conditional=True)


@app.route('/api/plex-status')
def api_plex_status():
    """Compare Plex's actual CinemaTrailersPrerollID with PreRollarr's expected value."""
    config = load_config()
    plex_url, plex_token, verify_ssl, timeout = _get_plex_settings(config)
    state = _resolve_active_state(config)
    separator = ',' if state['mode'] == 'sequential' else ';'
    expected = separator.join(state['files'])

    res = get_plex_current_preroll(plex_url, plex_token, verify_ssl=verify_ssl, timeout=timeout)
    if not res['ok']:
        return jsonify({
            'ok': False,
            'error': res['error'],
            'expected': expected,
        })

    actual = res['value']
    return jsonify({
        'ok': True,
        'in_sync': actual == expected,
        'expected': expected,
        'actual': actual,
    })


@app.route('/api/config')
def api_config():
    """Return events, always-patterns, active state, overlap warnings, and sync status."""
    config = load_config()
    root_path, plex_path = _get_paths(config)
    raw_events = config.get('events') or []
    today = datetime.now().date()
    overlap_info = _analyze_overlaps(raw_events, ref_year=today.year)
    state = _resolve_active_state(config, today=today)

    enriched_events = []
    for i, ev in enumerate(raw_events):
        ev_copy = dict(ev)
        ev_copy['enabled'] = ev.get('enabled', True) is not False
        mode = ev.get('mode', 'random')
        ev_copy['mode'] = mode if mode in VALID_MODES else 'random'
        ev_copy['priority'] = _get_event_priority(ev)
        ev_copy['holiday'] = ev.get('holiday') or None
        ev_copy['offset_start'] = _get_event_offset(ev, 'offset_start')
        ev_copy['offset_end'] = _get_event_offset(ev, 'offset_end')
        ev_copy['recurring'] = bool(ev.get('holiday')) or str(ev.get('start_date', '')).startswith('YYYY-')

        try:
            res_start, res_end = _resolve_event_date_range(ev, today.year)
            ev_copy['resolved_start_date'] = res_start.isoformat()
            ev_copy['resolved_end_date'] = res_end.isoformat()
        except ValueError:
            ev_copy['resolved_start_date'] = None
            ev_copy['resolved_end_date'] = None

        ev_media = get_mapped_media_entries(root_path, plex_path, ev.get('patterns', []))
        ev_copy['file_count'] = len(ev_media)
        ev_copy['files'] = ev_media
        ev_copy['overlapped_by'] = overlap_info[i]['overlapped_by']
        ev_copy['completely_shadowed'] = overlap_info[i]['completely_shadowed']
        enriched_events.append(ev_copy)

    always_patterns = _get_default_patterns(config)
    always_mode = _get_default_mode(config)
    always_media = get_mapped_media_entries(root_path, plex_path, always_patterns)

    holidays_meta = [
        {'id': key, 'date': _compute_holiday_date(key, today.year).isoformat()}
        for key in HOLIDAY_RULES
    ]

    return jsonify({
        'events': enriched_events,
        'always': always_patterns,
        'always_mode': always_mode,
        'always_file_count': len(always_media),
        'always_files': always_media,
        'active_index': state['active_index'],
        'date_matched_index': state['date_matched_index'],
        'active_files': state['files'],
        'active_media': state['media'],
        'fallback_reason': state['fallback_reason'],
        'sync_state': _get_sync_state_snapshot(),
        'holidays': holidays_meta,
    })


@app.route('/api/folders')
def api_folders():
    """List subdirectories up to 2 levels deep under root_path with video file counts."""
    config = load_config()
    root_path, plex_path = _get_paths(config)
    folders = ['/']
    folder_counts = {'/': len(get_plex_mapped_files(root_path, plex_path, ['/']))}

    try:
        real_root = os.path.realpath(root_path)
        for item in sorted(os.listdir(real_root)):
            if item.startswith('.'):
                continue
            level1_abs = os.path.join(real_root, item)
            if not os.path.isdir(level1_abs):
                continue
            rel1 = '/' + item
            folders.append(rel1)
            folder_counts[rel1] = len(get_plex_mapped_files(root_path, plex_path, [rel1]))

            try:
                for sub in sorted(os.listdir(level1_abs)):
                    if sub.startswith('.'):
                        continue
                    level2_abs = os.path.join(level1_abs, sub)
                    if os.path.isdir(level2_abs):
                        rel2 = f"{rel1}/{sub}"
                        folders.append(rel2)
                        folder_counts[rel2] = len(get_plex_mapped_files(root_path, plex_path, [rel2]))
            except OSError:
                continue
    except OSError:
        pass

    return jsonify({'folders': folders, 'folder_counts': folder_counts})


@app.route('/api/sync', methods=['POST'])
def api_sync():
    """Manually trigger an immediate Plex pre-roll sync."""
    result = update_prerolls()
    return jsonify({
        'ok': result['ok'],
        'sync': result,
        'sync_state': _get_sync_state_snapshot(),
    })


@app.route('/api/test-plex', methods=['POST'])
def api_test_plex():
    """Test connectivity and authentication against the Plex server."""
    return jsonify(test_plex_connection())


@app.route('/api/events', methods=['POST'])
def api_add_event():
    """Append a new fixed-date or movable-holiday event."""
    data = flask_request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': 'Invalid JSON payload.'}), 400

    name = (data.get('name') or '').strip() if isinstance(data.get('name'), str) else ''
    if not name or not data.get('patterns'):
        return jsonify({'error': 'All fields are required.'}), 400

    holiday = data.get('holiday')
    date_fields = {}
    if holiday:
        if not isinstance(holiday, str) or holiday not in HOLIDAY_RULES:
            return jsonify({'error': 'Invalid holiday rule.'}), 400
        off_start, err = _validate_offset(data.get('offset_start', 0), default=0)
        if err:
            return jsonify({'error': err}), 400
        off_end, err = _validate_offset(data.get('offset_end', 0), default=0)
        if err:
            return jsonify({'error': err}), 400
        if off_start > off_end:
            return jsonify({'error': 'offset_start cannot be greater than offset_end.'}), 400
        date_fields = {
            'holiday': holiday,
            'offset_start': off_start,
            'offset_end': off_end,
        }
    else:
        start_date = data.get('start_date')
        end_date = data.get('end_date')
        if not start_date or not end_date:
            return jsonify({'error': 'All fields are required.'}), 400
        if not _is_valid_date_str(start_date) or not _is_valid_date_str(end_date):
            return jsonify({'error': 'Dates must use YYYY-MM-DD format.'}), 400
        date_fields = {
            'start_date': start_date.strip(),
            'end_date': end_date.strip(),
        }

    config = load_config()
    root_path, _ = _get_paths(config)
    patterns, err = _validate_patterns(data.get('patterns'), root_path)
    if err:
        return jsonify({'error': err}), 400

    mode, err = _validate_mode(data.get('mode'), default='random')
    if err:
        return jsonify({'error': err}), 400

    enabled = data.get('enabled', True)
    if not isinstance(enabled, bool):
        return jsonify({'error': 'enabled must be a boolean.'}), 400

    priority, err = _validate_priority(data.get('priority'), default=0)
    if err:
        return jsonify({'error': err}), 400

    new_event = {
        'name': name,
        **date_fields,
        'patterns': patterns,
        'mode': mode,
        'priority': priority,
        'enabled': enabled,
    }
    config.setdefault('events', []).append(new_event)
    save_config(config)
    sync_result = update_prerolls(force=True)
    return jsonify({'ok': True, 'sync': sync_result}), 201


@app.route('/api/events/<int:index>', methods=['PUT'])
def api_update_event(index):
    """Update an existing event by index."""
    data = flask_request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': 'Invalid JSON payload.'}), 400

    config = load_config()
    events = config.get('events') or []
    if index < 0 or index >= len(events):
        return jsonify({'error': 'Event not found.'}), 404

    existing = events[index]
    name = data.get('name', existing.get('name', ''))
    if not isinstance(name, str) or not name.strip():
        return jsonify({'error': 'Event name is required.'}), 400
    name = name.strip()

    if 'holiday' in data:
        holiday = data.get('holiday')
    elif 'start_date' in data or 'end_date' in data:
        holiday = None
    else:
        holiday = existing.get('holiday')

    if holiday:
        if not isinstance(holiday, str) or holiday not in HOLIDAY_RULES:
            return jsonify({'error': 'Invalid holiday rule.'}), 400
        default_os = _get_event_offset(existing, 'offset_start')
        default_oe = _get_event_offset(existing, 'offset_end')
        off_start, err = _validate_offset(data.get('offset_start', default_os), default=default_os)
        if err:
            return jsonify({'error': err}), 400
        off_end, err = _validate_offset(data.get('offset_end', default_oe), default=default_oe)
        if err:
            return jsonify({'error': err}), 400
        if off_start > off_end:
            return jsonify({'error': 'offset_start cannot be greater than offset_end.'}), 400
        date_fields = {
            'holiday': holiday,
            'offset_start': off_start,
            'offset_end': off_end,
        }
    else:
        start_date = data.get('start_date', existing.get('start_date'))
        end_date = data.get('end_date', existing.get('end_date'))
        if not _is_valid_date_str(start_date) or not _is_valid_date_str(end_date):
            return jsonify({'error': 'Dates must use YYYY-MM-DD format.'}), 400
        date_fields = {
            'start_date': start_date.strip(),
            'end_date': end_date.strip(),
        }

    root_path, _ = _get_paths(config)
    raw_patterns = data.get('patterns', existing.get('patterns'))
    patterns, err = _validate_patterns(raw_patterns, root_path)
    if err:
        return jsonify({'error': err}), 400

    mode, err = _validate_mode(data.get('mode', existing.get('mode', 'random')))
    if err:
        return jsonify({'error': err}), 400

    enabled = data.get('enabled', existing.get('enabled', True))
    if not isinstance(enabled, bool):
        return jsonify({'error': 'enabled must be a boolean.'}), 400

    existing_prio = _get_event_priority(existing)
    priority, err = _validate_priority(data.get('priority', existing_prio), default=existing_prio)
    if err:
        return jsonify({'error': err}), 400

    events[index] = {
        'name': name,
        **date_fields,
        'patterns': patterns,
        'mode': mode,
        'priority': priority,
        'enabled': enabled,
    }
    save_config(config)
    sync_result = update_prerolls(force=True)
    return jsonify({'ok': True, 'sync': sync_result})


@app.route('/api/events/<int:index>/toggle', methods=['POST'])
def api_toggle_event(index):
    """Enable or pause an event by index."""
    config = load_config()
    events = config.get('events') or []
    if index < 0 or index >= len(events):
        return jsonify({'error': 'Event not found.'}), 404

    current_enabled = events[index].get('enabled', True) is not False
    new_enabled = not current_enabled
    events[index]['enabled'] = new_enabled
    save_config(config)
    sync_result = update_prerolls()
    return jsonify({'ok': True, 'enabled': new_enabled, 'sync': sync_result})


@app.route('/api/events/<int:index>', methods=['DELETE'])
def api_delete_event(index):
    """Delete an event by index."""
    config = load_config()
    events = config.get('events') or []
    if index < 0 or index >= len(events):
        return jsonify({'error': 'Event not found.'}), 404
    events.pop(index)
    save_config(config)
    sync_result = update_prerolls()
    return jsonify({'ok': True, 'sync': sync_result})


@app.route('/api/events/<int:index>/move', methods=['POST'])
def api_move_event(index):
    """Move an event up or down in the list (first-match-wins order matters)."""
    data = flask_request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': 'Invalid JSON payload.'}), 400

    direction = data.get('direction')
    if isinstance(direction, bool) or direction not in (-1, 1):
        return jsonify({'error': 'direction must be -1 or 1.'}), 400

    config = load_config()
    events = config.get('events') or []
    new_index = index + direction
    if index < 0 or index >= len(events) or new_index < 0 or new_index >= len(events):
        return jsonify({'error': 'Cannot move event in that direction.'}), 400

    events[index], events[new_index] = events[new_index], events[index]
    save_config(config)
    sync_result = update_prerolls()
    return jsonify({'ok': True, 'sync': sync_result})


@app.route('/api/events/reorder', methods=['POST'])
def api_reorder_event():
    """Move an event from one index to another (drag & drop)."""
    data = flask_request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': 'Invalid JSON payload.'}), 400

    from_idx = data.get('from')
    to_idx = data.get('to')
    if (
        isinstance(from_idx, bool) or isinstance(to_idx, bool)
        or not isinstance(from_idx, int) or not isinstance(to_idx, int)
    ):
        return jsonify({'error': 'Invalid indices.'}), 400

    config = load_config()
    events = config.get('events') or []
    if from_idx < 0 or from_idx >= len(events) or to_idx < 0 or to_idx >= len(events):
        return jsonify({'error': 'Invalid indices.'}), 400

    event = events.pop(from_idx)
    events.insert(to_idx, event)
    save_config(config)
    sync_result = update_prerolls()
    return jsonify({'ok': True, 'sync': sync_result})


@app.route('/api/events/sort-by-priority', methods=['POST'])
def api_sort_events_by_priority():
    """Stably sort events by descending priority (highest first)."""
    config = load_config()
    events = config.get('events') or []
    events.sort(key=lambda ev: -_get_event_priority(ev))
    config['events'] = events
    save_config(config)
    sync_result = update_prerolls()
    return jsonify({'ok': True, 'sync': sync_result})


@app.route('/api/always', methods=['PUT'])
def api_update_always():
    """Update the default (always) patterns and playback mode."""
    data = flask_request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': 'Invalid JSON payload.'}), 400

    config = load_config()
    root_path, _ = _get_paths(config)
    patterns, err = _validate_patterns(data.get('patterns', ['/']), root_path)
    if err:
        return jsonify({'error': err}), 400

    existing_mode = _get_default_mode(config)
    mode, err = _validate_mode(data.get('mode', existing_mode), default=existing_mode)
    if err:
        return jsonify({'error': err}), 400

    config.setdefault('always', [{'name': 'Default', 'patterns': ['/']}])
    if not config['always'] or not isinstance(config['always'][0], dict):
        config['always'] = [{'name': 'Default', 'patterns': ['/']}]
    config['always'][0]['patterns'] = patterns
    config['always'][0]['mode'] = mode

    save_config(config)
    sync_result = update_prerolls()
    return jsonify({'ok': True, 'sync': sync_result})


def start_web():
    """Start the web server using Waitress (falling back to Flask dev server)."""
    port = int(os.getenv('WEB_PORT', '7919'))
    logger.info("PreRollarr Web UI available at http://0.0.0.0:%d", port)
    try:
        from waitress import serve
        serve(app, host='0.0.0.0', port=port, threads=4)
    except ImportError:
        logger.warning("Waitress is not installed; falling back to Flask development server.")
        app.run(host='0.0.0.0', port=port, debug=False, use_reloader=False)


if __name__ == "__main__":
    poll_thread = threading.Thread(target=main, daemon=True)
    poll_thread.start()
    start_web()
