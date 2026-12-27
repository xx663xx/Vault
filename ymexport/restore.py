"""Prepare verified local copies for tracks missing from Yandex Music."""
from __future__ import annotations

import argparse
import json
import logging
import re
import subprocess
import tempfile
import unicodedata
from hashlib import sha256
from pathlib import Path
from threading import Lock
from urllib.parse import urlsplit
from urllib.request import build_opener

from .logging_utils import configure_logging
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
from .storage import LockBusyError, read_json, read_yandex_token
from .transport import ApiError, NoRedirect, private_write

logger = logging.getLogger("ymexport.restore")
AUDIO_SUFFIXES = {'.mp3', '.flac', '.m4a', '.wav', '.ogg', '.opus', '.aiff', '.aac'}
PROJECT = PROJECT_ROOT
STATE = STATE_FILE
LIBRARY = MANUAL_FILES_DIR
OUTPUT = RESTORE_QUEUE_DIR

_PROBE_CACHE: dict[tuple[str, int, int], dict] = {}
_PROBE_CACHE_LOCK = Lock()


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


def probe_cached(path):
    """Run ffprobe with in-memory (path, size, mtime_ns) cache to avoid N*M subprocess calls."""
    resolved = Path(path).resolve()
    st = resolved.stat()
    key = (str(resolved), st.st_size, st.st_mtime_ns)
    with _PROBE_CACHE_LOCK:
        cached = _PROBE_CACHE.get(key)
    if cached is not None:
        return cached
    info = probe(resolved)
    with _PROBE_CACHE_LOCK:
        if len(_PROBE_CACHE) > 2048:
            _PROBE_CACHE.clear()
        _PROBE_CACHE[key] = info
    return info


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
    expected_dur = tags.get('duration_ms')
    if expected_dur:
        return abs(float(source['format'].get('duration', 'inf')) * 1000 - expected_dur) <= duration_tolerance_ms
    return float(source['format'].get('duration', '0')) >= 5.0


def matches_isrc(source, tags):
    actual = {key.casefold(): value for key, value in source['format'].get('tags', {}).items()}
    if not tags.get('isrc') or text_key(actual.get('isrc', '')) != text_key(tags['isrc']):
        return False
    expected_dur = tags.get('duration_ms')
    if expected_dur:
        return abs(float(source['format'].get('duration', 'inf')) * 1000 - expected_dur) <= 2000
    return float(source['format'].get('duration', '0')) >= 5.0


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
                  and not path.name.startswith('.')
                  and path.suffix.casefold() in AUDIO_SUFFIXES)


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
    return read_yandex_token(TOKEN_FILE)


def main(argv=None, *, progress_cb=None, result_out: dict | None = None):
    from .pipeline import (
        build_dry_run_summary,
        list_deleted_playlists,
        list_existing_unavailable,
        load_ledger,
        load_restore_config,
        restore_deleted_playlist,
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
    parser.add_argument('--dry-run', action='store_true', help='Показать пробный план восстановления без записи в аккаунт')
    parser.add_argument('--no-external', action='store_true', help='Не искать аудио на SoundCloud, YouTube и Bandcamp')
    parser.add_argument('--force-retry', action='store_true', help='Игнорировать паузу повтора для ненайденных треков')
    parser.add_argument('--track-id', help='Обработать только указанный ID трека (в том числе старый серый трек)')
    parser.add_argument('--include-existing-unavailable', action='store_true',
                        help='Включить в восстановление треки, которые уже были серыми до начала мониторинга')
    parser.add_argument('--list-existing-unavailable', action='store_true',
                        help='Показать список старых серых треков без запуска восстановления')
    parser.add_argument('--list-deleted-playlists', action='store_true',
                        help='Показать удаленные личные плейлисты, которые можно пересоздать из снимка')
    parser.add_argument('--restore-playlist', metavar='OWNER:KIND',
                        help='Пересоздать удаленный плейлист из последнего снимка state.json')
    parser.add_argument('--test-playlist', metavar='TITLE', help='Прогнать один трек в приватный тестовый плейлист')
    parser.add_argument('--enable-auto', action='store_true', help='Включить запись в реальные плейлисты по расписанию')
    parser.add_argument('--disable-auto', action='store_true', help='Отключить запись в реальные плейлисты по расписанию')
    parser.add_argument('--status', action='store_true', help='Показать сводку восстановленных треков и очереди')
    args = parser.parse_args(argv)
    safe_umask(0o077)
    configure_logging()
    try:
        if args.enable_auto or args.disable_auto:
            cfg = save_restore_config({**load_restore_config(), 'auto_restore_real_playlists': bool(args.enable_auto)})
            print(json.dumps(cfg, ensure_ascii=False, indent=2))
            return 0
        if not args.state.is_file():
            raise ApiError('Файл каталога еще не создан. Сначала обнови каталог: python3 -m ymexport update')
        state_data = read_json(args.state)
        if args.list_existing_unavailable:
            ledger = load_ledger(args.output, state_data['account_uid'])
            existing = list_existing_unavailable(state_data, ledger=ledger)
            print(json.dumps({'count': len(existing), 'tracks': existing}, ensure_ascii=False, indent=2))
            return 0
        if args.list_deleted_playlists:
            ledger = load_ledger(args.output, state_data['account_uid'])
            deleted = list_deleted_playlists(state_data, ledger)
            print(json.dumps({'count': len(deleted), 'playlists': deleted}, ensure_ascii=False, indent=2))
            return 0
        if args.dry_run:
            ledger = load_ledger(args.output, state_data['account_uid'])
            plan = build_dry_run_summary(
                state_data,
                args.library,
                args.output,
                ledger=ledger,
                include_existing_unavailable=bool(args.include_existing_unavailable),
            )
            print(plan['text'])
            return 0
        if args.status:
            ledger = load_ledger(args.output, state_data['account_uid'])
            print(json.dumps(format_restore_summary(ledger), ensure_ascii=False, indent=2))
            return 0
        client = YandexWriteClient(_read_token())
        if args.restore_playlist:
            ledger = load_ledger(args.output, state_data['account_uid'])
            res = restore_deleted_playlist(client, state_data, ledger, args.output, args.restore_playlist)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
        if args.test_playlist:
            result = run_test_playlist(
                state_data, args.library, args.output, client,
                track_id=args.track_id, playlist_title=args.test_playlist,
            )
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        cfg = load_restore_config()
        if args.state.resolve() == STATE.resolve() and (cfg.get('telegram_enabled') or cfg.get('telegram_notify_level', 'all') != 'off'):
            try:
                from .telegram_bot import poll_once
                poll_once(config=cfg, inside_monitor=True)
            except Exception as poll_exc:
                logger.warning('Ошибка poll_once в restore.main: %s', poll_exc)
        apply_writes = args.apply or (args.auto and cfg.get('auto_restore_real_playlists', False))
        report = run_restore_pipeline(
            state_data, args.library, args.output, client,
            apply_writes=apply_writes, allow_external=not args.no_external,
            only_track_id=args.track_id, force_retry=args.force_retry,
            retry_not_found_days=int(cfg.get('retry_not_found_days', 3)),
            cleanup_after_restore=bool(cfg.get('cleanup_after_restore', True)),
            upgrade_ugc_to_yandex_catalog=bool(cfg.get('upgrade_ugc_to_yandex_catalog', True)),
            include_existing_unavailable=bool(args.include_existing_unavailable),
            progress_cb=progress_cb,
        )
        if result_out is not None:
            result_out.update(report)
        ledger = load_ledger(args.output, state_data['account_uid'])
        if args.state.resolve() == STATE.resolve():
            sched_status = read_json(SCHEDULER_STATUS_FILE) or None if SCHEDULER_STATUS_FILE.is_file() else None
            private_write(MISSING_REPORT,
                          render_report(state_data, True, restore_ledger=ledger,
                                        scheduler_status=sched_status).encode('utf-8'))
            try:
                from .telegram_notify import notify_restore_changes
                notify_restore_changes(ledger, config=cfg)
            except Exception as notify_exc:
                logger.warning('Ошибка отправки уведомлений в restore.main: %s', notify_exc)
        print(json.dumps(report['counts'], ensure_ascii=False))
        return 0
    except LockBusyError as exc:
        logger.info('Восстановление пропущено (блокировка занята): %s', exc)
        parser.exit(42, f'Операция уже выполняется в другом процессе. {exc}\n')
    except (ApiError, OSError, ValueError) as exc:
        logger.error('Восстановление не выполнено: %s', exc)
        parser.exit(1, f'Восстановление не выполнено. {exc}\n')


if __name__ == '__main__':
    main()
