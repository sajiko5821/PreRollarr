import base64
import os
import tempfile
import unittest
from datetime import date, datetime
from unittest.mock import MagicMock, patch

import yaml

import main


class PreRollarrTestCase(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root_dir = os.path.join(self.tmpdir.name, 'prerolls')
        os.makedirs(self.root_dir, exist_ok=True)

        # Populate sample media folders and non-video noise files
        for folder in ['xmas', 'silvester', 'halloween', 'empty_event']:
            os.makedirs(os.path.join(self.root_dir, folder), exist_ok=True)
        os.makedirs(os.path.join(self.root_dir, 'xmas', 'nested'), exist_ok=True)

        self._touch(self.root_dir, 'default_b.mp4')
        self._touch(self.root_dir, 'default_a.mkv')
        self._touch(self.root_dir, '.DS_Store')
        self._touch(self.root_dir, 'Thumbs.db')
        self._touch(self.root_dir, 'poster.jpg')
        self._touch(self.root_dir, 'notes.txt')
        self._touch(self.root_dir, 'movie.nfo')

        self._touch(self.root_dir, 'xmas', 'xmas_2.mp4')
        self._touch(self.root_dir, 'xmas', 'xmas_1.MOV')
        self._touch(self.root_dir, 'xmas', 'readme.nfo')
        self._touch(self.root_dir, 'xmas', 'nested', 'deep.mp4')

        self._touch(self.root_dir, 'silvester', 'nye.mp4')
        self._touch(self.root_dir, 'halloween', 'spooky.mp4')

        self.config_path = os.path.join(self.tmpdir.name, 'config.yaml')
        self.orig_config_path = main.CONFIG_PATH
        main.CONFIG_PATH = self.config_path

        self.sample_config = {
            'plex': {'url': 'http://plex.local:32400', 'token': 'secret-token'},
            'paths': {'root_path': self.root_dir, 'plex_path': '/plex/PreRoll'},
            'always': [{'name': 'Default', 'mode': 'random', 'patterns': ['/']}],
            'events': [
                {
                    'name': 'New Year',
                    'start_date': 'YYYY-12-31',
                    'end_date': 'YYYY-01-02',
                    'patterns': ['/silvester'],
                    'mode': 'random',
                    'enabled': True,
                },
                {
                    'name': 'Christmas',
                    'start_date': 'YYYY-12-01',
                    'end_date': 'YYYY-12-30',
                    'patterns': ['/xmas'],
                    'mode': 'sequential',
                    'enabled': True,
                },
            ],
        }
        main.save_config(self.sample_config)
        main._record_sync_state(None, None, {
            'event_name': None,
            'files': [],
            'mode': 'random',
            'fallback_reason': None,
        })
        main.sync_state['last_sync'] = None
        main.sync_state['last_pushed_preroll'] = None
        main.sync_state['last_skipped'] = False

        self.client = main.app.test_client()

    def tearDown(self):
        main.CONFIG_PATH = self.orig_config_path
        self.tmpdir.cleanup()

    @staticmethod
    def _touch(*parts):
        path = os.path.join(*parts)
        with open(path, 'wb') as f:
            f.write(b'test')

    # ——— Date, Leap-Year, & Cross-Year Logic ———

    def test_cross_year_event_matching(self):
        self.assertTrue(main._is_date_in_range(date(2026, 12, 31), 'YYYY-12-31', 'YYYY-01-02'))
        self.assertTrue(main._is_date_in_range(date(2027, 1, 1), 'YYYY-12-31', 'YYYY-01-02'))
        self.assertTrue(main._is_date_in_range(date(2027, 1, 2), 'YYYY-12-31', 'YYYY-01-02'))
        self.assertFalse(main._is_date_in_range(date(2027, 1, 3), 'YYYY-12-31', 'YYYY-01-02'))
        self.assertFalse(main._is_date_in_range(date(2026, 12, 30), 'YYYY-12-31', 'YYYY-01-02'))

    def test_leap_year_event_clamping(self):
        self.assertTrue(main._is_date_in_range(date(2024, 2, 29), 'YYYY-02-29', 'YYYY-02-29'))
        self.assertFalse(main._is_date_in_range(date(2024, 2, 28), 'YYYY-02-29', 'YYYY-02-29'))
        # In non-leap year 2025, YYYY-02-29 clamps to Feb 28 cleanly without crashing
        self.assertTrue(main._is_date_in_range(date(2025, 2, 28), 'YYYY-02-29', 'YYYY-02-29'))

    def test_first_match_wins_and_disabled_skipped(self):
        cfg = {
            'paths': {'root_path': self.root_dir, 'plex_path': '/plex/PreRoll'},
            'always': [{'name': 'Default', 'patterns': ['/']}],
            'events': [
                {
                    'name': 'PausedEvent',
                    'start_date': 'YYYY-12-01',
                    'end_date': 'YYYY-12-30',
                    'patterns': ['/halloween'],
                    'enabled': False,
                },
                {
                    'name': 'Christmas',
                    'start_date': 'YYYY-12-01',
                    'end_date': 'YYYY-12-30',
                    'patterns': ['/xmas'],
                    'mode': 'sequential',
                },
            ],
        }
        state = main._resolve_active_state(cfg, today=date(2026, 12, 15))
        self.assertEqual(state['active_index'], 1)
        self.assertEqual(state['event_name'], 'Christmas')
        self.assertEqual(state['mode'], 'sequential')

    def test_empty_event_folder_falls_back_to_default(self):
        cfg = {
            'paths': {'root_path': self.root_dir, 'plex_path': '/plex/PreRoll'},
            'always': [{'name': 'Default', 'patterns': ['/']}],
            'events': [
                {
                    'name': 'EmptyEvent',
                    'start_date': 'YYYY-06-01',
                    'end_date': 'YYYY-06-10',
                    'patterns': ['/empty_event'],
                },
            ],
        }
        state = main._resolve_active_state(cfg, today=date(2026, 6, 5))
        self.assertEqual(state['active_index'], -1)
        self.assertEqual(state['date_matched_index'], 0)
        self.assertEqual(state['event_name'], 'Default')
        self.assertIsNotNone(state['fallback_reason'])
        self.assertEqual(
            state['files'],
            ['/plex/PreRoll/default_a.mkv', '/plex/PreRoll/default_b.mp4'],
        )

    # ——— Video Filtering & Path Safety ———

    def test_video_filtering_sorting_and_traversal_rejection(self):
        files = main.get_plex_mapped_files(
            self.root_dir,
            '/plex/PreRoll',
            ['/', '/xmas', '../outside', '/../../etc'],
        )
        self.assertEqual(files, [
            '/plex/PreRoll/default_a.mkv',
            '/plex/PreRoll/default_b.mp4',
            '/plex/PreRoll/xmas/xmas_1.MOV',
            '/plex/PreRoll/xmas/xmas_2.mp4',
        ])

    def test_prefix_replacement_does_not_corrupt_repeated_substrings(self):
        repeated_root = os.path.join(self.tmpdir.name, 'PreRoll')
        sub = os.path.join(repeated_root, 'PreRoll')
        os.makedirs(sub, exist_ok=True)
        self._touch(sub, 'clip.mp4')

        files = main.get_plex_mapped_files(repeated_root, '/media/PreRoll', ['/PreRoll'])
        self.assertEqual(files, ['/media/PreRoll/PreRoll/clip.mp4'])

    # ——— Overlap Detection & fallback_config.yaml Validation ———

    def test_overlap_detection_and_disabled_exclusion(self):
        events = [
            {'name': 'Specific', 'start_date': 'YYYY-10-31', 'end_date': 'YYYY-10-31', 'enabled': True},
            {'name': 'DisabledTop', 'start_date': 'YYYY-10-01', 'end_date': 'YYYY-10-31', 'enabled': False},
            {'name': 'Broad', 'start_date': 'YYYY-10-01', 'end_date': 'YYYY-10-31', 'enabled': True},
            {'name': 'CrossYear1', 'start_date': 'YYYY-12-30', 'end_date': 'YYYY-01-05', 'enabled': True},
            {'name': 'CrossYear2', 'start_date': 'YYYY-01-02', 'end_date': 'YYYY-01-10', 'enabled': True},
        ]
        overlaps = main._find_overlapped_by(events)
        self.assertEqual(overlaps[0], [])
        self.assertEqual(overlaps[1], [])
        self.assertEqual(overlaps[2], ['Specific'])
        self.assertEqual(overlaps[4], ['CrossYear1'])

    def test_priority_resolution_and_tie_breaker(self):
        cfg = {
            'paths': {'root_path': self.root_dir, 'plex_path': '/plex/PreRoll'},
            'always': [{'name': 'Default', 'patterns': ['/']}],
            'events': [
                {
                    'name': 'Autumn',
                    'start_date': 'YYYY-10-01',
                    'end_date': 'YYYY-10-31',
                    'patterns': ['/xmas'],
                    'priority': -10,
                },
                {
                    'name': 'Halloween',
                    'start_date': 'YYYY-10-12',
                    'end_date': 'YYYY-10-31',
                    'patterns': ['/halloween'],
                    'priority': 10,
                },
            ],
        }
        # Higher priority wins even though it is later in the list
        state = main._resolve_active_state(cfg, today=date(2026, 10, 20))
        self.assertEqual(state['active_index'], 1)
        self.assertEqual(state['event_name'], 'Halloween')
        self.assertEqual(state['priority'], 10)
        self.assertIsNone(state['fallback_reason'])

        # Equal priority falls back to list order (top wins)
        cfg['events'][0]['priority'] = 10
        state_tie = main._resolve_active_state(cfg, today=date(2026, 10, 20))
        self.assertEqual(state_tie['active_index'], 0)
        self.assertEqual(state_tie['event_name'], 'Autumn')

    def test_empty_higher_priority_event_falls_back_to_next_matching_event(self):
        cfg = {
            'paths': {'root_path': self.root_dir, 'plex_path': '/plex/PreRoll'},
            'always': [{'name': 'Default', 'patterns': ['/']}],
            'events': [
                {
                    'name': 'Autumn',
                    'start_date': 'YYYY-10-01',
                    'end_date': 'YYYY-10-31',
                    'patterns': ['/halloween'],
                    'priority': -10,
                },
                {
                    'name': 'EmptyHighPrio',
                    'start_date': 'YYYY-10-15',
                    'end_date': 'YYYY-10-25',
                    'patterns': ['/empty_event'],
                    'priority': 20,
                },
            ],
        }
        state = main._resolve_active_state(cfg, today=date(2026, 10, 20))
        self.assertEqual(state['active_index'], 0)
        self.assertEqual(state['date_matched_index'], 1)
        self.assertEqual(state['event_name'], 'Autumn')
        self.assertIn('EmptyHighPrio', state['fallback_reason'])

    def test_analyze_overlaps_partial_vs_complete_shadowing_with_priorities(self):
        events = [
            {'name': 'LowBroad', 'start_date': 'YYYY-10-01', 'end_date': 'YYYY-10-10', 'priority': -5},
            {'name': 'FirstHalf', 'start_date': 'YYYY-10-01', 'end_date': 'YYYY-10-05', 'priority': 10},
            {'name': 'SecondHalf', 'start_date': 'YYYY-10-06', 'end_date': 'YYYY-10-10', 'priority': 5},
            {'name': 'PartialOverlap', 'start_date': 'YYYY-10-05', 'end_date': 'YYYY-10-15', 'priority': 0},
        ]
        analysis = main._analyze_overlaps(events)
        # LowBroad (prio -5) is completely covered by FirstHalf (10), SecondHalf (5), and PartialOverlap (0)
        self.assertEqual(analysis[0]['overlapped_by'], ['FirstHalf', 'SecondHalf', 'PartialOverlap'])
        self.assertTrue(analysis[0]['completely_shadowed'])
        # PartialOverlap is overlapped on Oct 5..10 by FirstHalf & SecondHalf, free on Oct 11..15
        self.assertEqual(analysis[3]['overlapped_by'], ['FirstHalf', 'SecondHalf'])
        self.assertFalse(analysis[3]['completely_shadowed'])
        # Highest priority event has no overlaps
        self.assertEqual(analysis[1], {'overlapped_by': [], 'completely_shadowed': False})

    def test_fallback_config_has_no_completely_shadowed_events(self):
        fallback_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'fallback_config.yaml')
        with open(fallback_path, 'r', encoding='utf-8') as f:
            cfg = yaml.safe_load(f)

        events = cfg.get('events', [])
        self.assertGreater(len(events), 0)

        analysis = main._analyze_overlaps(events)
        for idx, info in enumerate(analysis):
            self.assertFalse(info['completely_shadowed'], f"Event {events[idx]['name']} is completely shadowed")

        # Ensure every event in fallback_config.yaml wins priority resolution on at least 1 day of 2026
        seen_indices = set()
        for day_ord in range(date(2026, 1, 1).toordinal(), date(2026, 12, 31).toordinal() + 1):
            d = date.fromordinal(day_ord)
            matched = [
                (idx, main._get_event_priority(ev))
                for idx, ev in enumerate(events)
                if main._is_event_active_on_date(ev, d)
            ]
            if matched:
                matched.sort(key=lambda item: (-item[1], item[0]))
                seen_indices.add(matched[0][0])

        self.assertEqual(seen_indices, set(range(len(events))))

    # ——— Playback Modes & Plex API Sync ———

    @patch('main.requests.put')
    def test_update_prerolls_sequential_vs_random_separator(self, mock_put):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_put.return_value = mock_resp

        # Force Christmas (sequential) to match today via explicit date mock
        with patch('main.datetime') as mock_dt:
            mock_dt.now.return_value.date.return_value = date(2026, 12, 15)
            mock_dt.now.return_value.isoformat.return_value = '2026-12-15T12:00:00'
            result = main.update_prerolls()

        self.assertTrue(result['ok'])
        self.assertEqual(result['mode'], 'sequential')
        _, kwargs = mock_put.call_args
        self.assertEqual(
            kwargs['params']['CinemaTrailersPrerollID'],
            '/plex/PreRoll/xmas/xmas_1.MOV,/plex/PreRoll/xmas/xmas_2.mp4',
        )

        # Default (random) uses semicolon
        mock_put.reset_mock()
        with patch('main.datetime') as mock_dt:
            mock_dt.now.return_value.date.return_value = date(2026, 7, 15)
            mock_dt.now.return_value.isoformat.return_value = '2026-07-15T12:00:00'
            result = main.update_prerolls()

        self.assertTrue(result['ok'])
        self.assertEqual(result['mode'], 'random')
        _, kwargs = mock_put.call_args
        self.assertEqual(
            kwargs['params']['CinemaTrailersPrerollID'],
            '/plex/PreRoll/default_a.mkv;/plex/PreRoll/default_b.mp4',
        )

    # ——— Flask API Endpoints ———

    def test_health_and_index_page(self):
        res_health = self.client.get('/api/health')
        self.assertEqual(res_health.status_code, 200)
        self.assertEqual(res_health.get_json(), {'status': 'ok'})

        res_index = self.client.get('/')
        self.assertEqual(res_index.status_code, 200)
        self.assertIn(b'PreRollarr', res_index.data)

        res_logo = self.client.get('/logo.png')
        self.assertEqual(res_logo.status_code, 200)
        self.assertEqual(res_logo.content_type, 'image/png')
        res_logo.close()

        res_fav = self.client.get('/favicon.ico')
        self.assertEqual(res_fav.status_code, 200)
        self.assertEqual(res_fav.content_type, 'image/png')
        res_fav.close()

    def test_api_config_and_folders(self):
        res_cfg = self.client.get('/api/config')
        self.assertEqual(res_cfg.status_code, 200)
        data = res_cfg.get_json()
        self.assertEqual(len(data['events']), 2)
        self.assertEqual(data['events'][1]['file_count'], 2)
        self.assertEqual(data['always_file_count'], 2)

        res_folders = self.client.get('/api/folders')
        self.assertEqual(res_folders.status_code, 200)
        fdata = res_folders.get_json()
        self.assertIn('/xmas', fdata['folders'])
        self.assertIn('/xmas/nested', fdata['folders'])
        self.assertEqual(fdata['folder_counts']['/xmas'], 2)
        self.assertEqual(fdata['folder_counts']['/xmas/nested'], 1)

    @patch('main.requests.put')
    def test_api_event_crud_toggle_move_reorder_and_always(self, mock_put):
        mock_put.return_value = MagicMock(status_code=200)

        # Invalid JSON / bad date / traversal rejected with 400
        self.assertEqual(
            self.client.post('/api/events', data='not-json', content_type='application/json').status_code,
            400,
        )
        self.assertEqual(
            self.client.post('/api/events', json={
                'name': 'BadDate',
                'start_date': 'invalid',
                'end_date': 'YYYY-10-31',
                'patterns': ['/halloween'],
            }).status_code,
            400,
        )
        self.assertEqual(
            self.client.post('/api/events', json={
                'name': 'Traversal',
                'start_date': 'YYYY-10-01',
                'end_date': 'YYYY-10-31',
                'patterns': ['../../etc'],
            }).status_code,
            400,
        )

        # Invalid priority rejected with 400
        for bad_prio in ['high', True, 1001, -1001]:
            self.assertEqual(
                self.client.post('/api/events', json={
                    'name': 'BadPrio',
                    'start_date': 'YYYY-10-01',
                    'end_date': 'YYYY-10-31',
                    'patterns': ['/halloween'],
                    'priority': bad_prio,
                }).status_code,
                400,
            )

        # Create valid event with priority
        res_add = self.client.post('/api/events', json={
            'name': 'Halloween',
            'start_date': 'YYYY-10-12',
            'end_date': 'YYYY-10-31',
            'patterns': ['/halloween'],
            'mode': 'sequential',
            'priority': 15,
            'enabled': True,
        })
        self.assertEqual(res_add.status_code, 201)
        self.assertTrue(res_add.get_json()['ok'])
        self.assertEqual(main.load_config()['events'][2]['priority'], 15)

        # Sort by priority puts Halloween (15) first while preserving order of New Year & Christmas (0)
        res_sort = self.client.post('/api/events/sort-by-priority')
        self.assertEqual(res_sort.status_code, 200)
        self.assertEqual(
            [e['name'] for e in main.load_config()['events']],
            ['Halloween', 'New Year', 'Christmas'],
        )
        # Reorder back to index 2 for remaining assertions
        self.client.post('/api/events/reorder', json={'from': 0, 'to': 2})

        # Update event
        res_upd = self.client.put('/api/events/2', json={'name': 'Spooky Season'})
        self.assertEqual(res_upd.status_code, 200)

        # Toggle pause/enable
        res_tog = self.client.post('/api/events/2/toggle')
        self.assertEqual(res_tog.status_code, 200)
        self.assertFalse(res_tog.get_json()['enabled'])

        # Move up
        res_move = self.client.post('/api/events/2/move', json={'direction': -1})
        self.assertEqual(res_move.status_code, 200)
        names = [e['name'] for e in main.load_config()['events']]
        self.assertEqual(names, ['New Year', 'Spooky Season', 'Christmas'])

        # Reorder back to 2
        res_reord = self.client.post('/api/events/reorder', json={'from': 1, 'to': 2})
        self.assertEqual(res_reord.status_code, 200)
        names = [e['name'] for e in main.load_config()['events']]
        self.assertEqual(names, ['New Year', 'Christmas', 'Spooky Season'])

        # Update always
        res_always = self.client.put('/api/always', json={'patterns': ['/xmas'], 'mode': 'sequential'})
        self.assertEqual(res_always.status_code, 200)
        cfg = main.load_config()
        self.assertEqual(cfg['always'][0]['mode'], 'sequential')
        self.assertEqual(cfg['always'][0]['patterns'], ['/xmas'])

        # Delete event
        res_del = self.client.delete('/api/events/2')
        self.assertEqual(res_del.status_code, 200)
        self.assertEqual(len(main.load_config()['events']), 2)

    @patch('main.requests.get')
    @patch('main.requests.put')
    def test_api_sync_and_test_plex(self, mock_put, mock_get):
        mock_put.return_value = MagicMock(status_code=200)
        res_sync = self.client.post('/api/sync')
        self.assertEqual(res_sync.status_code, 200)
        sync_data = res_sync.get_json()
        self.assertTrue(sync_data['ok'])
        self.assertIsNotNone(sync_data['sync_state']['last_sync'])

        mock_get_ok = MagicMock(status_code=200)
        mock_get_ok.json.return_value = {'MediaContainer': {'friendlyName': 'HomePlex'}}
        mock_get.return_value = mock_get_ok
        res_test = self.client.post('/api/test-plex')
        self.assertEqual(res_test.status_code, 200)
        self.assertEqual(res_test.get_json(), {'ok': True, 'server_name': 'HomePlex'})

        mock_get.return_value = MagicMock(status_code=401)
        res_unauth = self.client.post('/api/test-plex')
        self.assertFalse(res_unauth.get_json()['ok'])

    # ——— Midnight Polling, Redundant Sync Skip, Movable Holidays, One-Time, Media, Drift & Auth ———

    def test_seconds_until_next_run_clamps_to_midnight(self):
        # Far from midnight: sleeps full interval
        noon = datetime(2026, 6, 10, 12, 0, 0)
        self.assertEqual(main._seconds_until_next_run(21600, now=noon), 21600.0)

        # 10 minutes before midnight: clamps to 10m + 5s = 605s
        late = datetime(2026, 6, 10, 23, 50, 0)
        self.assertEqual(main._seconds_until_next_run(21600, now=late), 605.0)

    @patch('main.requests.put')
    def test_scheduled_update_skips_unchanged_prerolls(self, mock_put):
        mock_put.return_value = MagicMock(status_code=200)

        first = main.update_prerolls(force=False)
        self.assertTrue(first['ok'])
        self.assertFalse(first['skipped'])
        self.assertEqual(mock_put.call_count, 1)

        second = main.update_prerolls(force=False)
        self.assertTrue(second['ok'])
        self.assertTrue(second['skipped'])
        self.assertEqual(mock_put.call_count, 1)

        forced = main.update_prerolls(force=True)
        self.assertTrue(forced['ok'])
        self.assertFalse(forced['skipped'])
        self.assertEqual(mock_put.call_count, 2)

    def test_movable_holidays_and_one_time_events(self):
        self.assertEqual(main._compute_easter_sunday(2024), date(2024, 3, 31))
        self.assertEqual(main._compute_easter_sunday(2025), date(2025, 4, 20))
        self.assertEqual(main._compute_easter_sunday(2026), date(2026, 4, 5))
        self.assertEqual(main._compute_easter_sunday(2027), date(2027, 3, 28))

        self.assertEqual(main._compute_holiday_date('good_friday', 2026), date(2026, 4, 3))
        self.assertEqual(main._compute_holiday_date('ascension', 2026), date(2026, 5, 14))
        self.assertEqual(main._compute_holiday_date('pentecost', 2026), date(2026, 5, 24))
        self.assertEqual(main._compute_holiday_date('mothers_day', 2026), date(2026, 5, 10))
        self.assertEqual(main._compute_holiday_date('thanksgiving_us', 2026), date(2026, 11, 26))
        self.assertEqual(main._compute_holiday_date('advent_1', 2026), date(2026, 11, 29))

        cfg = {
            'paths': {'root_path': self.root_dir, 'plex_path': '/plex/PreRoll'},
            'always': [{'name': 'Default', 'patterns': ['/']}],
            'events': [
                {
                    'name': 'Easter',
                    'holiday': 'easter',
                    'offset_start': -7,
                    'offset_end': 1,
                    'patterns': ['/xmas'],
                    'priority': 10,
                },
                {
                    'name': 'OneTime2026',
                    'start_date': '2026-06-14',
                    'end_date': '2026-06-14',
                    'patterns': ['/halloween'],
                    'priority': 10,
                },
            ],
        }
        # Easter 2026 is Apr 5 -> active Mar 29 .. Apr 6
        self.assertEqual(main._resolve_active_state(cfg, today=date(2026, 3, 29))['event_name'], 'Easter')
        self.assertEqual(main._resolve_active_state(cfg, today=date(2026, 4, 6))['event_name'], 'Easter')
        self.assertEqual(main._resolve_active_state(cfg, today=date(2026, 4, 7))['event_name'], 'Default')

        # One-time event matches in 2026, not 2027
        self.assertEqual(main._resolve_active_state(cfg, today=date(2026, 6, 14))['event_name'], 'OneTime2026')
        self.assertEqual(main._resolve_active_state(cfg, today=date(2027, 6, 14))['event_name'], 'Default')

    @patch('main.requests.put')
    def test_api_movable_holiday_crud(self, mock_put):
        mock_put.return_value = MagicMock(status_code=200)

        res_bad = self.client.post('/api/events', json={
            'name': 'BadHoliday',
            'holiday': 'unknown_holiday',
            'patterns': ['/xmas'],
        })
        self.assertEqual(res_bad.status_code, 400)

        res_bad_offset = self.client.post('/api/events', json={
            'name': 'BadOffset',
            'holiday': 'easter',
            'offset_start': 5,
            'offset_end': 1,
            'patterns': ['/xmas'],
        })
        self.assertEqual(res_bad_offset.status_code, 400)

        res_ok = self.client.post('/api/events', json={
            'name': 'DynamicEaster',
            'holiday': 'easter',
            'offset_start': -2,
            'offset_end': 1,
            'patterns': ['/xmas'],
            'priority': 5,
        })
        self.assertEqual(res_ok.status_code, 201)
        cfg = main.load_config()
        self.assertEqual(cfg['events'][2]['holiday'], 'easter')
        self.assertEqual(cfg['events'][2]['offset_start'], -2)

    def test_api_media_streaming_and_security(self):
        res_ok = self.client.get('/api/media?path=/xmas/xmas_2.mp4')
        self.assertEqual(res_ok.status_code, 200)
        res_ok.close()

        # Non-video & traversal rejected
        self.assertEqual(self.client.get('/api/media?path=/xmas/readme.nfo').status_code, 404)
        self.assertEqual(self.client.get('/api/media?path=../../etc/passwd').status_code, 400)
        self.assertEqual(self.client.get('/api/media').status_code, 400)

    @patch('main.requests.get')
    def test_api_plex_status_in_sync_and_drift(self, mock_get):
        state = main._resolve_active_state(main.load_config())
        sep = ',' if state['mode'] == 'sequential' else ';'
        expected = sep.join(state['files'])

        mock_in_sync = MagicMock(status_code=200)
        mock_in_sync.json.return_value = {
            'MediaContainer': {
                'Setting': [{'id': 'CinemaTrailersPrerollID', 'value': expected}],
            },
        }
        mock_get.return_value = mock_in_sync
        res1 = self.client.get('/api/plex-status')
        self.assertEqual(res1.status_code, 200)
        self.assertTrue(res1.get_json()['in_sync'])

        mock_drift = MagicMock(status_code=200)
        mock_drift.json.return_value = {
            'MediaContainer': {
                'Setting': [{'id': 'CinemaTrailersPrerollID', 'value': '/other/file.mp4'}],
            },
        }
        mock_get.return_value = mock_drift
        res2 = self.client.get('/api/plex-status')
        self.assertEqual(res2.status_code, 200)
        self.assertFalse(res2.get_json()['in_sync'])

    def test_optional_basic_auth(self):
        with patch.dict(os.environ, {'AUTH_USER': 'admin', 'AUTH_PASS': 's3cr3t'}):
            # Health endpoint stays open for Docker HEALTHCHECK
            self.assertEqual(self.client.get('/api/health').status_code, 200)
            # Protected routes reject missing/bad creds
            self.assertEqual(self.client.get('/api/config').status_code, 401)
            bad_token = base64.b64encode(b'admin:wrong').decode('ascii')
            self.assertEqual(
                self.client.get('/api/config', headers={'Authorization': f'Basic {bad_token}'}).status_code,
                401,
            )
            # Valid creds succeed
            ok_token = base64.b64encode(b'admin:s3cr3t').decode('ascii')
            self.assertEqual(
                self.client.get('/api/config', headers={'Authorization': f'Basic {ok_token}'}).status_code,
                200,
            )


if __name__ == '__main__':
    unittest.main()
