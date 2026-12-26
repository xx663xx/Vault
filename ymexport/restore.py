"""Prepare verified local copies for tracks missing from Yandex Music."""

import argparse
import json
import os
import re
import shutil
import subprocess
import tempfile
import unicodedata
from hashlib import sha256
from urllib.parse import urlsplit
from urllib.request import build_opener
from collections import Counter
from pathlib import Path

from .archive import now
from .monitor import probe_track
from .paths import (
    MANUAL_FILES_DIR,
    MISSING_REPORT,
    PROJECT_ROOT,
    RESTORE_QUEUE_DIR,
    SCHEDULER_STATUS_FILE,
    STATE_FILE,
    TOKEN_FILE,
)
from .platform_utils import find_executable, hidden_subprocess_kwargs, safe_umask
from .transport import ApiError, NoRedirect, Yandex, dump_json, private_write

AUDIO_SUFFIXES = {'.mp3', '.flac', '.m4a', '.wav', '.ogg', '.opus', '.aiff', '.aac'}
PROJECT = PROJECT_ROOT
STATE = STATE_FILE
LIBRARY = MANUAL_FILES_DIR
OUTPUT = RESTORE_QUEUE_DIR


def media_tool(name):
    executable = find_executable(name, project_root=PROJECT)
    if executable:
        return executable
    raise OSError(f'Не найден {name}.')


def probe(path):
    result = subprocess.run(
        [media_tool('ffprobe'), '-v', 'error', '-show_format', '-show_streams', '-of', 'json', str(path)],
        capture_output=True, text=True, check=True, timeout=30, **hidden_subprocess_kwargs(),
    )
    return json.loads(result.stdout)


def text_key(value):
    return ' '.join(unicodedata.normalize('NFKC', value).casefold().split())


def artist_key(value):
    return text_key(re.sub(r'\s*[,;]\s*', '; ', value))


def title_for(metadata):
    title = metadata.get('title', '')
    version = metadata.get('version')
    if title and version and not text_key(title).endswith(text_key(f'({version})')):
        title += f' ({version})'
    return title


def matches(source, tags, *, duration_tolerance_ms=2000):
    actual = {key.casefold(): value for key, value in source['format'].get('tags', {}).items()}
    if text_key(actual.get('title', '')) != text_key(tags['title']):
        return False
    if artist_key(actual.get('artist', '')) != artist_key(tags['artist']):
        return False
    if tags.get('album') and text_key(actual.get('album', '')) != text_key(tags['album']):
        return False
    expected_isrc = tags.get('isrc', '')
    actual_isrc = actual.get('isrc', '')
    if expected_isrc and actual_isrc and text_key(actual_isrc) != text_key(expected_isrc):
        return False
    return abs(float(source['format'].get('duration', 'inf')) * 1000 - tags['duration_ms']) <= duration_tolerance_ms


def matches_isrc(source, tags):
    actual = {key.casefold(): value for key, value in source['format'].get('tags', {}).items()}
    if not tags.get('isrc') or text_key(actual.get('isrc', '')) != text_key(tags['isrc']):
        return False
    return abs(float(source['format'].get('duration', 'inf')) * 1000 - tags['duration_ms']) <= 2000


def cover_index(source):
    return next((stream['index'] for stream in source.get('streams', [])
                 if stream.get('disposition', {}).get('attached_pic')), None)


def catalog_cover_uri(tracks, album):
    if not album:
        return ''
    for track in tracks:
        for release in track.get('albums') or []:
            if isinstance(release, dict) and text_key(release.get('title') or '') == text_key(album):
                if release.get('coverUri'):
                    return release['coverUri']
    return ''


def save_catalog_cover(uri, directory):
    uri = uri if '://' in uri else 'https://' + uri.lstrip('/')
    url = urlsplit(uri.replace('%%', '1000x1000'))
    if (url.scheme != 'https' or url.netloc not in {'avatars.yandex.net', 'avatars.mds.yandex.net'}
            or not url.path.startswith(('/get-music-content/', '/get-music-user-content/'))):
        raise ValueError('Адрес не относится к обложкам Яндекс Музыки.')
    prefix = directory / sha256(url.geturl().encode()).hexdigest()
    for suffix in ('.jpg', '.png'):
        if prefix.with_suffix(suffix).is_file():
            return prefix.with_suffix(suffix)
    limit = 5 * 1024 * 1024
    with build_opener(NoRedirect()).open(url.geturl(), timeout=12) as response:
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError('Обложка превышает 5 МБ.')
    if data.startswith(b'\xff\xd8\xff'):
        suffix = '.jpg'
    elif data.startswith(b'\x89PNG\r\n\x1a\n'):
        suffix = '.png'
    else:
        raise ValueError('Обложка получена в неизвестном формате.')
    path = prefix.with_suffix(suffix)
    private_write(path, data)
    return path


def write_mp3(source, source_cover, artwork, output, tags, *, duration_tolerance_ms=2000):
    with tempfile.TemporaryDirectory(prefix='.restore-', dir=output.parent) as folder:
        temporary = Path(folder) / 'track.mp3'
        command = [media_tool('ffmpeg'), '-v', 'error', '-nostdin', '-i', str(source)]
        if artwork:
            command += ['-i', str(artwork)]
        command += ['-map', '0:a:0', '-map', '1:v:0' if artwork else f'0:{source_cover}']
        command += ['-map_metadata', '-1', '-c:a', 'libmp3lame', '-b:a', '320k',
                    '-vf', 'format=yuvj420p', '-c:v', 'mjpeg', '-disposition:v:0', 'attached_pic',
                    '-metadata:s:v', 'title=Album cover', '-metadata:s:v', 'comment=Cover (front)',
                    '-id3v2_version', '3']
        for key in ('title', 'artist', 'album', 'isrc'):
            if tags.get(key):
                command += ['-metadata', f'{key}={tags[key]}']
        if tags.get('year'):
            command += ['-metadata', f'date={tags["year"]}']
        subprocess.run(command + [str(temporary)], capture_output=True, check=True, timeout=180,
                       **hidden_subprocess_kwargs())
        result = probe(temporary)
        final_tags = {key.casefold(): value for key, value in result['format'].get('tags', {}).items()}
        required = [k for k in ('title', 'artist', 'album') if tags.get(k)]
        if (cover_index(result) is None
                or not matches(result, tags, duration_tolerance_ms=duration_tolerance_ms)
                or any(final_tags.get(key) != tags[key] for key in required)):
            raise ValueError('Проверка тегов или обложки готового MP3 не прошла.')
        temporary.replace(output)


def candidate_files(library):
    return sorted(path for path in library.rglob('*') if path.is_file() and not path.is_symlink()
                  and path.suffix.casefold() in AUDIO_SUFFIXES)


def prepare(state, library, output, *, api=None):
    from .__main__ import locked

    output.mkdir(parents=True, exist_ok=True, mode=0o700)
    with locked(output):
        return prepare_queue(state, library, output, api)


def prepare_queue(state, library, output, api):
    tracks = state['tracks']
    losses = {event['track_id']: event for event in state['events'] if event['kind'] == 'platform_unavailable'}
    if api is not None:
        account = api.result('/account/status')
        if not isinstance(account, dict) or str((account.get('account') or {}).get('uid')) != str(state['account_uid']):
            raise ApiError('Аккаунт Яндекса отличается от аккаунта каталога.')
    collections = {str(collection['id']): collection for collection in state['collections']}
    sources = []
    for path in candidate_files(library):
        try:
            sources.append((path, probe(path)))
        except (OSError, ValueError, subprocess.SubprocessError):
            continue
    items = []
    for track_id, event in losses.items():
        track = tracks[track_id]
        if track['status'] != 'unavailable':
            continue
        metadata = track['metadata']
        tags = {'title': title_for(metadata), 'artist': ', '.join(metadata.get('artists', [])),
                'album': metadata.get('album', ''), 'duration_ms': metadata.get('duration_ms'),
                'isrc': metadata.get('isrc', '')}
        destinations = []
        for collection_id, membership in event['previous_memberships'].items():
            collection = collections.get(collection_id, {})
            if collection_id == 'likes':
                kind = 'likes'
            elif str(collection.get('owner_uid')) == str(state['account_uid']):
                kind = 'owned_playlist'
            else:
                kind = 'unwritable_playlist'
            destinations.append({'id': collection_id, 'kind': kind, **membership})
        item = {'track_id': track_id, 'lost_at': event['at'], **tags, 'destinations': destinations,
                'album_cover_uri': metadata.get('album_cover_uri', ''), 'status': 'metadata_incomplete'}
        items.append(item)
        artwork = None
        if api is not None:
            try:
                availability, matches_from_catalog = probe_track(api, track_id)
            except ApiError:
                availability, matches_from_catalog = 'unknown', []
            item.update(availability=availability, availability_checked_at=now())
            item['album_cover_uri'] = (catalog_cover_uri(matches_from_catalog, tags['album'])
                                       or item['album_cover_uri'])
            if item['album_cover_uri']:
                try:
                    artwork = save_catalog_cover(item['album_cover_uri'], output / 'covers')
                    item['cover_file'] = str(artwork)
                except (ApiError, OSError, ValueError):
                    item['cover_status'] = 'catalog_cover_unavailable'
            if availability != 'unavailable':
                item['status'] = 'available_again' if availability == 'available' else 'availability_unconfirmed'
                continue
        if not all(tags[key] for key in ('title', 'artist', 'album', 'duration_ms')):
            continue
        candidates = [(path, source) for path, source in sources if matches(source, tags)]
        if not candidates and artwork:
            candidates = [(path, source) for path, source in sources if matches_isrc(source, tags)]
        if len(candidates) != 1:
            item['status'] = 'ambiguous_file' if candidates else 'missing_file'
            continue
        source, source_info = candidates[0]
        if artwork is None:
            artwork = next((path for suffix in ('.jpg', '.jpeg', '.png')
                            if (path := source.with_suffix(suffix)).is_file()), None)
        source_cover = cover_index(source_info)
        if not artwork and source_cover is None:
            item['status'] = 'missing_cover'
            continue
        filename = re.sub(r'[^A-Za-z0-9_-]', '_', track_id) + '.mp3'
        destination = output / filename
        try:
            write_mp3(source, source_cover, artwork, destination, tags)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            item.update(status='preparation_failed', error=str(error))
        else:
            item.update(status='ready', file=str(destination), source=str(source))
    report = {'catalog_updated_at': state['updated_at'], 'library': str(library),
              'counts': dict(Counter(item['status'] for item in items)), 'items': items}
    dump_json(output / 'queue.json', report)
    return report


def format_restore_summary(ledger: dict) -> dict:
    restored = []
    queued = []
    for tid, item in (ledger.get('tracks') or {}).items():
        dests = [
            {'id': d['id'], 'title': d['title'], 'status': d.get('status'), 'position': d.get('applied_position')}
            for d in (item.get('destinations') or {}).values()
        ]
        row = {
            'source_track_id': tid,
            'title': item.get('title'),
            'artist': item.get('artist'),
            'status': item.get('status'),
            'strategy': item.get('strategy'),
            'source_origin': item.get('source_origin'),
            'copy_track_id': item.get('copy_track_id'),
            'audio_quality': item.get('audio_quality'),
            'destinations': dests,
            'last_error': item.get('last_error', ''),
        }
        if item.get('status') == 'restored':
            restored.append(row)
        else:
            queued.append(row)
    return {'restored': restored, 'queued': queued, 'test_runs': ledger.get('test_runs') or {}}


def _read_token() -> str:
    if not TOKEN_FILE.exists():
        raise ApiError(
            'Сначала выполни вход в Яндекс Музыку: python3 -m ymexport login '
            '(или открой Vault.command / Vault.cmd).'
        )
    token = json.loads(TOKEN_FILE.read_text(encoding='utf-8')).get('access_token')
    if not isinstance(token, str) or not token or any(c.isspace() for c in token):
        raise ApiError('Локальный токен Яндекса отсутствует или поврежден.')
    return token


def main(argv=None):
    from .pipeline import (
        list_existing_unavailable,
        load_ledger,
        load_restore_config,
        run_restore_pipeline,
        run_test_playlist,
        save_restore_config,
    )
    from .reports import render as render_report
    from .yandex_write import YandexWriteClient

    parser = argparse.ArgumentParser(description='Конвейер автоматического восстановления пропавших треков.')
    parser.add_argument('--state', type=Path, default=STATE)
    parser.add_argument('--library', type=Path, default=LIBRARY)
    parser.add_argument('--output', type=Path, default=OUTPUT)
    parser.add_argument('--apply', action='store_true', help='Записать восстановленные треки в реальные плейлисты и лайки')
    parser.add_argument('--auto', action='store_true', help='Использовать режим из data/monitoring/restore-config.json')
    parser.add_argument('--no-external', action='store_true', help='Не искать аудио на SoundCloud, YouTube и Bandcamp')
    parser.add_argument('--force-retry', action='store_true', help='Игнорировать паузу повтора для ненайденных треков')
    parser.add_argument('--track-id', help='Обработать только указанный ID трека (в том числе старый серый трек)')
    parser.add_argument('--include-existing-unavailable', action='store_true',
                        help='Включить в восстановление треки, которые уже были серыми до начала мониторинга')
    parser.add_argument('--list-existing-unavailable', action='store_true',
                        help='Показать список старых серых треков без запуска восстановления')
    parser.add_argument('--test-playlist', metavar='TITLE', help='Прогнать один трек в приватный тестовый плейлист')
    parser.add_argument('--enable-auto', action='store_true', help='Включить запись в реальные плейлисты по расписанию')
    parser.add_argument('--disable-auto', action='store_true', help='Отключить запись в реальные плейлисты по расписанию')
    parser.add_argument('--status', action='store_true', help='Показать сводку восстановленных треков и очереди')
    args = parser.parse_args(argv)
    safe_umask(0o077)
    try:
        if args.enable_auto or args.disable_auto:
            cfg = save_restore_config({**load_restore_config(), 'auto_restore_real_playlists': bool(args.enable_auto)})
            print(json.dumps(cfg, ensure_ascii=False, indent=2))
            return 0
        if not args.state.is_file():
            raise ApiError('Файл каталога еще не создан. Сначала обнови каталог: python3 -m ymexport update')
        state_data = json.loads(args.state.read_text(encoding='utf-8'))
        if args.list_existing_unavailable:
            ledger = load_ledger(args.output, state_data['account_uid'])
            existing = list_existing_unavailable(state_data, ledger=ledger)
            print(json.dumps({'count': len(existing), 'tracks': existing}, ensure_ascii=False, indent=2))
            return 0
        if args.status:
            ledger = load_ledger(args.output, state_data['account_uid'])
            print(json.dumps(format_restore_summary(ledger), ensure_ascii=False, indent=2))
            return 0
        client = YandexWriteClient(_read_token())
        if args.test_playlist:
            result = run_test_playlist(
                state_data, args.library, args.output, client,
                track_id=args.track_id, playlist_title=args.test_playlist,
            )
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        cfg = load_restore_config()
        if args.state.resolve() == STATE.resolve() and cfg.get('telegram_enabled'):
            try:
                from .telegram_bot import poll_once
                poll_once(config=cfg)
            except Exception:
                pass
        apply_writes = args.apply or (args.auto and cfg.get('auto_restore_real_playlists', False))
        report = run_restore_pipeline(
            state_data, args.library, args.output, client,
            apply_writes=apply_writes, allow_external=not args.no_external,
            only_track_id=args.track_id, force_retry=args.force_retry,
            retry_not_found_days=int(cfg.get('retry_not_found_days', 3)),
            cleanup_after_restore=bool(cfg.get('cleanup_after_restore', True)),
            upgrade_ugc_to_yandex_catalog=bool(cfg.get('upgrade_ugc_to_yandex_catalog', True)),
            include_existing_unavailable=bool(args.include_existing_unavailable),
        )
        ledger = load_ledger(args.output, state_data['account_uid'])
        if args.state.resolve() == STATE.resolve():
            sched_status = None
            if SCHEDULER_STATUS_FILE.is_file():
                try:
                    sched_status = json.loads(SCHEDULER_STATUS_FILE.read_text(encoding='utf-8'))
                except (OSError, ValueError):
                    sched_status = None
            private_write(MISSING_REPORT,
                          render_report(state_data, True, restore_ledger=ledger,
                                        scheduler_status=sched_status).encode('utf-8'))
            try:
                from .telegram_notify import notify_restore_changes
                notify_restore_changes(ledger, config=cfg)
            except Exception:
                pass
        print(json.dumps(report['counts'], ensure_ascii=False))
        return 0
    except (ApiError, OSError, ValueError) as exc:
        parser.exit(1, f'Восстановление не выполнено. {exc}\n')


def prepare_project(state=STATE, library=LIBRARY, output=OUTPUT, *, api):
    library.mkdir(parents=True, exist_ok=True, mode=0o700)
    return prepare(json.loads(state.read_text(encoding='utf-8')), library.resolve(), output.resolve(), api=api)


if __name__ == '__main__':
    main()
