import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from ymexport.archive import Snapshot
from ymexport.demo import DemoApi
from ymexport.exporter import Exporter
from ymexport.monitor import merge_library, render, run
from ymexport.transport import ApiError


class MonitorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.api = DemoApi()
        self.library = Exporter(self.api, Snapshot(Path(self.temp.name) / 'source'), notify=lambda _: None).run()
        self.state = merge_library(None, self.library, self.api)

    def without(self, tid, cid=None):
        library = copy.deepcopy(self.library)
        library['occurrences'] = [e for e in library['occurrences'] if not
                                  (e['track_id'] == tid and (cid is None or e['collection_id'] == cid))]
        library['finished_at'] = '2026-10-30T12:00:00+00:00'
        return library

    def test_lost_like_but_available_is_not_called_deleted(self):
        state = merge_library(self.state, self.without('4'), self.api)
        self.assertEqual(state['tracks']['4']['status'], 'absent')
        self.assertIn('likes', state['tracks']['4']['historical_memberships'])
        self.assertNotIn('Трек 4', render(state))
        self.assertNotIn('Трек 4', render(state, True))
        self.assertEqual(state['events'], [])

    def test_deleted_track_retains_metadata_and_all_memberships(self):
        api = Mock()
        api.result.return_value = [{'id': '1', 'error': 'not-found'}]
        state = merge_library(self.state, self.without('1'), api)
        record = state['tracks']['1']
        self.assertEqual(record['status'], 'unavailable')
        self.assertEqual(record['metadata']['title'], 'Обычный трек')
        self.assertEqual(set(record['historical_memberships']), {'likes', '123:1'})
        self.assertNotIn('Обычный трек', render(state))
        self.assertIn('Обычный трек', render(state, True))
        self.assertEqual(self.state['tracks']['1']['status'], 'present')

    def test_existing_gray_track_does_not_enter_problem_document(self):
        self.assertNotIn('Серый восстановленный трек', render(self.state))
        self.assertNotIn('Серый восстановленный трек', render(self.state, True))
        self.assertEqual(self.state['events'], [])

    def test_removal_from_one_playlist_preserves_other_memberships(self):
        state = merge_library(self.state, self.without('1', 'likes'), self.api)
        self.assertEqual(state['tracks']['1']['status'], 'present')
        self.assertEqual(set(state['tracks']['1']['memberships']), {'123:1'})
        self.assertEqual(state['events'], [])
        self.assertNotIn('Обычный трек', render(state, True))

    def test_manually_removed_track_is_not_reported_if_unavailable_later(self):
        removed = merge_library(self.state, self.without('4'), self.api)
        api = Mock()
        api.result.return_value = [{'id': '4', 'available': False}]
        later = merge_library(removed, self.without('4'), api)
        self.assertFalse(later['tracks']['4'].get('platform_loss', False))
        self.assertNotIn('Трек 4', render(later, True))
        self.assertEqual(later['events'], [])

    def test_new_gray_track_does_not_create_historical_incident(self):
        self.assertFalse(self.state['tracks']['2'].get('platform_loss', False))
        self.assertFalse(self.state['tracks']['3'].get('platform_loss', False))

    def test_new_like_is_rendered_first_and_positions_follow_latest_source(self):
        library = copy.deepcopy(self.library)
        # Simulate a new upload prepended to likes while the dict still contains old IDs first.
        row = copy.deepcopy(next(e for e in library['occurrences'] if e['track_id']=='upload-one'))
        row.update(collection_id='likes', source_position=1)
        for e in library['occurrences']:
            if e['collection_id']=='likes':
                e['source_position'] += 1
        library['occurrences'].insert(0, row)
        state = merge_library(self.state, library, self.api)
        page = render(state)
        self.assertLess(page.index('<td>Моя запись</td>'), page.index('<td>Обычный трек (Original)</td>'))
        self.assertEqual(state['tracks']['upload-one']['memberships']['likes']['positions'], [1])

    def test_personal_upload_keeps_source_type_and_filename(self):
        record = self.state['tracks']['upload-one']
        self.assertTrue(record['metadata']['is_upload'])
        self.assertEqual(record['metadata']['upload_owner_uids'], ['123'])
        self.assertEqual(record['metadata']['filename'], 'my_file.mp3')
        page = render(self.state)
        self.assertIn('Личная загрузка', page)
        self.assertIn('my_file.mp3', page)
        self.assertIn('<td>Моя запись</td>', page)

    def test_conflicting_endpoints_do_not_report_manual_removal_as_platform_loss(self):
        api = Mock()
        def result(path, data=None):
            if path == '/tracks/4':
                return [{'id': '4', 'available': False, 'error': 'no-rights'}]
            if path == '/tracks' and data == {'track-ids': '4'}:
                return [{'id': '4', 'available': True}]
            return self.api.result(path, data)
        api.result.side_effect = result
        state = merge_library(self.state, self.without('4'), api)
        self.assertEqual(state['tracks']['4']['status'], 'unknown')
        self.assertFalse(state['tracks']['4'].get('platform_loss', False))
        self.assertEqual(state['events'], [])

    def test_public_reports_can_live_outside_private_monitoring_data(self):
        folder = Path(self.temp.name) / 'program' / 'monitoring'
        public = Path(self.temp.name) / 'public'
        run(DemoApi(), folder, notify=lambda _: None, reports=public)
        first = json.loads((folder / 'state.json').read_text(encoding='utf-8'))
        run(DemoApi(), folder, notify=lambda _: None, reports=public)
        self.assertTrue((public / 'catalog.html').is_file())
        self.assertTrue((public / 'missing-tracks.html').is_file())
        self.assertFalse(list(folder.glob('*.html')))
        self.assertEqual(first['events'], json.loads((folder / 'state.json').read_text(encoding='utf-8'))['events'])

    def test_network_error_does_not_mutate_old_state(self):
        original = copy.deepcopy(self.state)
        api = Mock()
        api.result.side_effect = ApiError('offline')
        with self.assertRaises(ApiError):
            merge_library(self.state, self.without('4'), api)
        self.assertEqual(self.state, original)

    def test_incomplete_source_is_rejected(self):
        library = copy.deepcopy(self.library)
        library['issues'].append({'type': 'request_failed', 'blocking': True})
        with self.assertRaises(ApiError):
            merge_library(self.state, library, self.api)

    def test_counter_disagreement_preserves_old_membership(self):
        library = self.without('1', '123:1')
        library['issues'].append({'type': 'source_count_disagreement', 'blocking': True, 'context': '123:1'})
        state = merge_library(self.state, library, self.api)
        self.assertTrue(state['tracks']['1']['memberships']['123:1']['unverified'])
        self.assertEqual(state['events'], [])

    def test_account_switch_rejected(self):
        library = copy.deepcopy(self.library)
        library['account_uid'] = 'other'
        with self.assertRaises(ApiError):
            merge_library(self.state, library, self.api)

    def test_repeated_scan_reuses_documents_and_cleans_temporary_exports(self):
        folder = Path(self.temp.name) / 'monitor'
        run(DemoApi(), folder, notify=lambda _: None)
        first = json.loads((folder / 'state.json').read_text())
        run(DemoApi(), folder, notify=lambda _: None)
        second = json.loads((folder / 'state.json').read_text())
        self.assertEqual(first['events'], second['events'])
        self.assertEqual(len(list(folder.glob('*.html'))), 2)
        self.assertFalse(list(folder.glob('.scan-*')))

    def test_recovery_returns_to_current_catalog_but_preserves_history(self):
        api = Mock()
        api.result.return_value = [{'id': '1', 'available': False}]
        gone = merge_library(self.state, self.without('1'), api)
        back = merge_library(gone, self.library, self.api)
        self.assertEqual(back['tracks']['1']['status'], 'present')
        self.assertIn('Обычный трек', render(back))
        self.assertIn('Обычный трек', render(back, True))


if __name__ == '__main__':
    unittest.main()
