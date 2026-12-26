import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, Mock, patch

from ymexport.pipeline import run_restore_pipeline
from ymexport.restore import catalog_cover_uri, cover_index, matches_isrc, media_tool, probe, save_catalog_cover

from tests.test_pipeline import FakeYandexWriteClient


class RestoreTests(unittest.TestCase):
    def test_uses_cover_of_matching_album_from_yandex(self):
        uri = 'avatars.yandex.net/get-music-content/123/cover/%%'
        tracks = [{'albums': [{'title': 'Another Release', 'coverUri': 'other'},
                              {'title': 'Original Release', 'coverUri': uri}]}]
        self.assertEqual(catalog_cover_uri(tracks, 'Original Release'), uri)
        with TemporaryDirectory() as folder, patch('ymexport.restore.build_opener') as opener:
            response = MagicMock()
            image = b'\xff\xd8\xffmock-jpeg'
            response.__enter__.return_value.read.return_value = image
            opener.return_value.open.return_value = response
            directory = Path(folder)
            path = save_catalog_cover(uri, directory)
            self.assertEqual(path.read_bytes(), image)
            self.assertEqual(save_catalog_cover(uri, directory), path)
            opener.return_value.open.assert_called_once_with(
                'https://avatars.yandex.net/get-music-content/123/cover/1000x1000', timeout=12,
            )
            with self.assertRaises(ValueError):
                save_catalog_cover('https://example.com/audio.mp3', directory)

    def test_isrc_match_ignores_bad_title_but_checks_duration(self):
        file = {'format': {'duration': '183', 'tags': {'title': 'unknown', 'ISRC': 'AA0000000000'}}}
        self.assertTrue(matches_isrc(file, {'duration_ms': 183500, 'isrc': 'AA0000000000'}))
        self.assertFalse(matches_isrc(file, {'duration_ms': 200000, 'isrc': 'AA0000000000'}))

    def test_prepares_full_audio_and_rejects_different_mix(self):
        try:
            ffmpeg = media_tool('ffmpeg')
            media_tool('ffprobe')
        except OSError as error:
            self.skipTest(str(error))

        with TemporaryDirectory() as folder:
            root = Path(folder)
            library = root / 'library'
            library.mkdir()
            source = library / 'track.flac'
            subprocess.run([ffmpeg, '-v', 'error', '-f', 'lavfi', '-i', 'sine=frequency=440:duration=3',
                            '-metadata', 'title=Test track (Test Mix)', '-metadata', 'artist=Test Artist',
                            '-metadata', 'album=Test Album', str(source)], check=True)
            subprocess.run([ffmpeg, '-v', 'error', '-f', 'lavfi', '-i', 'color=c=blue:s=64x64',
                            '-frames:v', '1', str(source.with_suffix('.jpg'))], check=True)
            metadata = {'title': 'Test track', 'version': 'Test Mix', 'artists': ['Test Artist'],
                        'album': 'Test Album', 'duration_ms': 3000}
            state = {
                'updated_at': '2026-12-25',
                'account_uid': '42',
                'collections': [{'id': '42:1', 'owner_uid': '42'}],
                'tracks': {'123': {'status': 'unavailable', 'metadata': metadata}},
                'events': [{'track_id': '123', 'kind': 'platform_unavailable', 'at': '2026-12-25',
                            'previous_memberships': {'likes': {'title': 'Мне нравится', 'positions': [3]},
                                                     '42:1': {'title': 'хаус', 'positions': [2]}}}],
            }
            output = root / 'queue'
            client = FakeYandexWriteClient()
            client.probe_responses['123'] = [{'id': '123', 'available': False, 'error': 'no-rights'}]
            report = run_restore_pipeline(
                state, library, output, client,
                apply_writes=False, allow_external=False, notify=lambda *_: None,
            )
            item = report['items'][0]
            self.assertEqual(item['status'], 'ready', item)
            dests = item['destinations']
            self.assertEqual(dests['likes']['target_positions'], [3])
            self.assertEqual(dests['42:1']['target_positions'], [2])
            self.assertEqual([dests['likes']['kind'], dests['42:1']['kind']], ['likes', 'owned_playlist'])
            prepared = probe(Path(item['prepared_file']))
            self.assertIsNotNone(cover_index(prepared))
            self.assertAlmostEqual(float(prepared['format']['duration']), 3, delta=0.1)

            self.assertEqual(
                run_restore_pipeline(state, library, output, client, apply_writes=False, allow_external=False, notify=lambda *_: None)['counts'],
                {'ready': 1},
            )
            self.assertEqual(len(list(output.glob('*.mp3'))), 1)
            client.probe_responses['123'] = [{'id': '123', 'available': True}]
            verified = run_restore_pipeline(
                state, library, output, client,
                apply_writes=False, allow_external=False, notify=lambda *_: None,
            )
            self.assertEqual(verified['counts'], {'available_again': 1})

            # Different mix must not match the existing local file.
            client.probe_responses['123'] = [{'id': '123', 'available': False, 'error': 'no-rights'}]
            metadata['version'] = 'Different Mix'
            output2 = root / 'queue2'
            self.assertEqual(
                run_restore_pipeline(state, library, output2, client, apply_writes=False, allow_external=False, notify=lambda *_: None)['counts'],
                {'missing_file': 1},
            )
