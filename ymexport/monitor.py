"""Persistent read-only library monitor. Daily source exports are temporary."""
from __future__ import annotations

import argparse
import copy
import json
import logging
from pathlib import Path

from .archive import MemorySnapshot, now
from .exporter import Exporter, base_id, identify_metadata
from .logging_utils import configure_logging
from .paths import (
    CATALOG_REPORT_NAME,
    MISSING_REPORT,
    MISSING_REPORT_NAME,
    MONITORING_DIR,
    PROJECT_ROOT,
    REPORTS_DIR,
    RESTORE_QUEUE_DIR,
    SCHEDULER_STATUS_FILE,
    TOKEN_FILE,
)
from .storage import LockBusyError, invalidate_json_cache, read_json, read_yandex_token
from .transport import ApiError, Yandex, dump_json, private_write, segment

logger = logging.getLogger("ymexport.monitor")
PROJECT = PROJECT_ROOT
FIELDS = ('title', 'artists', 'album', 'version', 'filename', 'duration_ms', 'isrc',
          'album_cover_uri', 'is_upload', 'upload_owner_uids', 'metadata_status')


def probe_track(api, tid):
    """Return availability and metadata for the same track ID."""
    def matching(result):
        if not isinstance(result, list):
            return []
        return [t for t in result if isinstance(t, dict) and base_id(t.get('id', '')) == tid]

    def unavailable(track):
        return track.get('available') is False or track.get('error') in ('not-found', 'no-rights')

    def available(track):
        return track.get('available') is True and not track.get('error')

    try:
        matches = matching(api.result('/tracks/' + segment(tid)))
    except ApiError as exc:
        if exc.status != 404:
            raise
        return 'unknown', []
    if any(unavailable(track) for track in matches):
        confirmed = matching(api.result('/tracks', {'track-ids': tid}))
        if (any(unavailable(track) for track in confirmed)
                and not any(available(track) for track in matches + confirmed)):
            return 'unavailable', matches + confirmed
        return 'unknown', matches + confirmed
    elif any(available(track) for track in matches):
        return 'available', matches
    return 'unknown', matches


def merge_library(state, library, api):
    """Build next state without mutating the committed state."""
    blocking = [i for i in library['issues'] if i.get('blocking')]
    # Some saved annual playlists have inconsistent server counters. Keep their
    # known entries, but never infer removal from those incomplete collections.
    if any(i['type'] != 'source_count_disagreement' for i in blocking):
        details = '; '.join(i['type'] + ' [' + i.get('context', '') + ']'
                            for i in blocking if i['type'] != 'source_count_disagreement')
        raise ApiError('Неполное чтение медиатеки. Предыдущее состояние сохранено. ' + details)
    batch_errors = [
        i for i in library['issues']
        if i.get('type') == 'batch_missing'
        or (i.get('type') == 'request_failed' and str(i.get('context', '')).startswith('tracks:batch:'))
    ]
    if batch_errors:
        raise ApiError('Ошибка чтения метаданных. Предыдущее состояние сохранено.')
    if state and state['account_uid'] != library['account_uid']:
        raise ApiError('Аккаунт отличается от аккаунта каталога.')
    result = copy.deepcopy(state) if state else {
        'schema': 1, 'account_uid': library['account_uid'], 'tracks': {}, 'events': []}
    timestamp = library['finished_at']
    uncertain = {i['context'] for i in blocking}
    collections = {c['id']: c for c in library['collections']}
    current = {}
    for row in library['occurrences']:
        tid = base_id(row['track_id'])
        item = current.setdefault(tid, {'metadata': {}, 'memberships': {}, 'unavailable': False})
        for field in FIELDS:
            if row.get(field):
                item['metadata'][field] = row[field]
        cid = row['collection_id']
        member = item['memberships'].setdefault(cid, {'title': collections[cid]['title'], 'positions': []})
        member['positions'].append(row['source_position'])
        item['unavailable'] |= row['source_unavailable']
    def _needs_probe(tid, item, prev_record):
        if item and not item['unavailable']:
            return False
        if item and item['unavailable']:
            # Already confirmed unavailable earlier and fresh batch still marks it unavailable.
            if (
                prev_record
                and prev_record.get('status') == 'unavailable'
                and (prev_record.get('metadata') or {}).get('metadata_status') == 'identified'
            ):
                return False
            return True
        # Not present in current collections: skip long-gone unwatched tracks without platform_loss.
        if (
            prev_record
            and not prev_record.get('watching')
            and not prev_record.get('platform_loss')
            and prev_record.get('status') in ('absent', 'unavailable')
        ):
            return False
        return True

    to_probe = []
    for tid in dict.fromkeys([*result['tracks'], *current]):
        item = current.get(tid)
        if _needs_probe(tid, item, result['tracks'].get(tid)):
            to_probe.append(tid)
    probed_map = {}
    if len(to_probe) > 1:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=4) as pool:
            for tid, res in zip(to_probe, pool.map(lambda t: probe_track(api, t), to_probe)):
                probed_map[tid] = res

    for tid in dict.fromkeys([*result['tracks'], *current]):
        existing_prev = result['tracks'].get(tid)
        need_probe = _needs_probe(tid, current.get(tid), existing_prev)
        record = result['tracks'].setdefault(tid, {'track_id': tid, 'first_seen': timestamp,
                    'metadata': {}, 'memberships': {}, 'historical_memberships': {}, 'status': 'unknown'})
        previous_status = record['status']
        previous_members = copy.deepcopy(record['memberships'])
        item = current.get(tid)
        memberships = copy.deepcopy(item['memberships']) if item else {}
        for cid, member in previous_members.items():
            if cid in uncertain and cid not in memberships:
                memberships[cid] = {**member, 'unverified': True}
        if item:
            record['metadata'].update(item['metadata'])
            record['last_seen'] = timestamp
            status = 'unavailable' if item['unavailable'] else 'present'
        else:
            status = previous_status
        if need_probe:
            # A lost like can still exist in the catalog. Probe the ID instead
            # of claiming that removal from a user's library is a rights loss.
            availability, matches = probed_map[tid] if tid in probed_map else probe_track(api, tid)
            status = ('present' if item else 'absent') if availability == 'available' else availability
            if matches:
                metadata = identify_metadata([('probe', t) for t in matches])
                record['metadata'].update({k: metadata[k] for k in FIELDS if metadata.get(k)})
            if memberships and not item and status == 'absent':
                status = 'unknown'
        record['memberships'] = memberships
        record['historical_memberships'].update(previous_members)
        record['historical_memberships'].update(memberships)
        record['status'] = status
        # Only a transition from a watched, available library track counts.
        # Once the user removes an available track from all collections, stop
        # watching it until it is added again, even if it later loses rights.
        platform_loss = bool(record.get('watching', False) and status == 'unavailable')
        recovery = bool(record.get('platform_loss') and previous_status == 'unavailable' and status == 'present')
        if platform_loss:
            record['platform_loss'] = True
            record.setdefault('first_platform_loss', timestamp)
        record['watching'] = bool(item and status == 'present')
        if platform_loss or recovery:
            event = {'at': timestamp, 'track_id': tid, 'from': previous_status, 'to': status,
                     'kind': 'platform_unavailable' if platform_loss else 'restored',
                     'previous_memberships': previous_members, 'memberships': copy.deepcopy(memberships),
                     'removed_from': {cid: m for cid, m in previous_members.items() if cid not in memberships}}
            result['events'].append(event)
        if status == 'unavailable':
            record.setdefault('first_unavailable', timestamp)
    result.update(updated_at=timestamp, collections=library['collections'], warnings=library['issues'],
                  source_summary=library['summary'])
    return result


def render(state, problems=False, restore_ledger=None, scheduler_status=None):
    from .reports import render as render_report
    return render_report(state, problems, restore_ledger=restore_ledger, scheduler_status=scheduler_status)


def run(api, output, notify=print, reports=None, *, progress_cb=None):
    from .__main__ import locked
    output = Path(output)
    is_default_output = output.resolve() == MONITORING_DIR.resolve()
    report_dir = Path(reports) if reports is not None else (REPORTS_DIR if is_default_output else output)
    output.mkdir(parents=True, exist_ok=True, mode=0o700)
    report_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

    def _wrapped_notify(msg: str) -> None:
        notify(msg)
        if progress_cb is not None:
            try:
                progress_cb({"kind": "monitor", "stage": str(msg)})
            except Exception:
                pass

    with locked(output):
        state_path = output / 'state.json'
        state = read_json(state_path) if state_path.exists() else None
        library = Exporter(
            api,
            MemorySnapshot(api.token),
            notify=_wrapped_notify,
            fast_monitor=True,
            known_tracks=(state or {}).get('tracks'),
            known_collections=(state or {}).get('collections'),
            read_workers=4,
        ).run()
        if progress_cb is not None:
            try:
                progress_cb({"kind": "monitor", "stage": "🧾 Сравниваю изменения и обновляю каталог…"})
            except Exception:
                pass
        try:
            next_state = merge_library(state, library, api)
        except ApiError:
            dump_json(output / 'last-failed-scan.json', {'at': now(),
                      'issues': library['issues'], 'summary': library['summary']})
            raise
        # Render before committing; state is authoritative and reports can be regenerated.
        existing_ledger = None
        existing_sched = None
        if is_default_output:
            ledger_file = RESTORE_QUEUE_DIR / 'restore-state.json'
            if ledger_file.is_file():
                existing_ledger = read_json(ledger_file) or None
            if SCHEDULER_STATUS_FILE.is_file():
                existing_sched = read_json(SCHEDULER_STATUS_FILE) or None
        pages = [
            (name, render(next_state, problems, restore_ledger=existing_ledger if problems else None,
                          scheduler_status=existing_sched if problems else None))
            for name, problems in [(CATALOG_REPORT_NAME, False), (MISSING_REPORT_NAME, True)]
        ]
        dump_json(state_path, next_state, compact=True)
        invalidate_json_cache(state_path)
        for name, page in pages:
            private_write(report_dir / name, page.encode('utf-8'))
        counts = {status: sum(r['status'] == status for r in next_state['tracks'].values())
                  for status in ('present', 'unavailable', 'absent', 'unknown')}
        summary = {'updated_at': next_state['updated_at'], 'counts': counts,
                   'new_events': len(next_state['events']) - len((state or {}).get('events', [])),
                   'warnings': len(next_state['warnings'])}
        dump_json(output / 'last-run.json', summary)
        return summary


def main(argv=None, *, progress_cb=None):
    from .platform_utils import safe_umask

    parser = argparse.ArgumentParser(description='Обновить постоянный каталог Яндекс Музыки, не меняя аккаунт.')
    parser.add_argument('--output', type=Path, default=MONITORING_DIR)
    args = parser.parse_args(argv)
    safe_umask(0o077)
    configure_logging()
    try:
        token = read_yandex_token(TOKEN_FILE)
        api = Yandex(token)
        scan_summary = run(api, args.output, progress_cb=progress_cb)
        print(json.dumps(scan_summary, ensure_ascii=False, indent=2))
    except LockBusyError as exc:
        logger.info('Мониторинг пропущен: %s', exc)
        print('Мониторинг уже выполняется в другом процессе.')
        return 42
    except ApiError as exc:
        logger.error('Мониторинг не завершен: %s', exc)
        print('Мониторинг не завершен: ' + str(exc))
        if exc.status == 401:
            try:
                from .telegram_notify import notify_critical_error
                notify_critical_error(
                    'token_expired',
                    'Нужно заново войти в аккаунт Яндекс Музыки, потому что старый токен перестал работать.\n'
                    'Открой Vault.command / Vault.cmd (пункт «Войти в Яндекс Музыку») '
                    'или выполни в терминале: python3 -m ymexport login',
                )
            except Exception as notify_exc:
                logger.warning('Не удалось отправить уведомление об истекшем токене: %s', notify_exc)
        return 41 if exc.status == 401 else 1
    except (OSError, ValueError) as exc:
        logger.error('Мониторинг не завершен (IO/Value): %s', exc)
        print('Мониторинг не завершен: ' + str(exc))
        return 1
    if args.output.resolve() == MONITORING_DIR.resolve():
        from .pipeline import cleanup_orphaned_artifacts, load_ledger, load_restore_config, run_restore_pipeline
        from .restore import LIBRARY, OUTPUT, STATE, format_restore_summary
        from .self_update import maybe_update_ytdlp
        from .telegram_notify import notify_restore_changes
        from .yandex_write import YandexWriteClient
        try:
            config = load_restore_config()
            if config.get('telegram_enabled') or config.get('telegram_notify_level', 'all') != 'off':
                try:
                    from .telegram_bot import poll_once
                    poll_once(config=config, inside_monitor=True)
                except Exception as poll_exc:
                    logger.warning('Ошибка poll_once перед конвейером: %s', poll_exc)
                # Re-read config in case user toggled settings via Telegram buttons!
                config = load_restore_config()
            if config.get('auto_update_ytdlp', True):
                try:
                    maybe_update_ytdlp(
                        reason='scheduled',
                        interval_days=int(config.get('ytdlp_auto_update_days', 30)),
                    )
                except Exception as upd_exc:
                    logger.warning('Ошибка автообновления yt-dlp: %s', upd_exc)
            state_data = read_json(STATE)
            writer = YandexWriteClient(token)
            queue = run_restore_pipeline(
                state_data,
                LIBRARY,
                OUTPUT,
                writer,
                apply_writes=bool(config.get('auto_restore_real_playlists', False)),
                allow_external=True,
                retry_not_found_days=int(config.get('retry_not_found_days', 3)),
                cleanup_after_restore=bool(config.get('cleanup_after_restore', True)),
                upgrade_ugc_to_yandex_catalog=bool(config.get('upgrade_ugc_to_yandex_catalog', True)),
                progress_cb=progress_cb,
            )
            ledger = load_ledger(OUTPUT, state_data['account_uid'])
            try:
                cleanup_orphaned_artifacts(OUTPUT, LIBRARY, ledger)
            except Exception as clean_exc:
                logger.debug('Ошибка фоновой очистки артефактов: %s', clean_exc)
            sched_status = read_json(SCHEDULER_STATUS_FILE) or None if SCHEDULER_STATUS_FILE.is_file() else None
            private_write(MISSING_REPORT,
                          render(state_data, True, restore_ledger=ledger, scheduler_status=sched_status).encode('utf-8'))
            try:
                notify_restore_changes(ledger, config=config)
            except Exception as notify_exc:
                logger.warning('Ошибка отправки уведомлений об изменениях: %s', notify_exc)
            summary = format_restore_summary(ledger)
            print('Очередь восстановления', json.dumps(queue['counts'], ensure_ascii=False))
            upgraded_note = f", заменено на оригинал Яндекса: {len(queue.get('upgraded') or [])}" if queue.get('upgraded') else ""
            print(f"Восстановлено: {len(summary['restored'])}, в очереди: {len(summary['queued'])}{upgraded_note}, "
                  f"автозапись в реальные плейлисты: {'вкл' if config.get('auto_restore_real_playlists') else 'выкл'}.")
        except LockBusyError as exc:
            logger.info('Конвейер восстановления уже запущен в другом процессе: %s', exc)
            print('Каталог обновлен, но конвейер восстановления уже выполняется в другом процессе.')
            return 42
        except (ApiError, OSError, ValueError) as exc:
            logger.error('Ошибка конвейера восстановления: %s', exc)
            print('Каталог обновлен. Ошибка конвейера восстановления. ' + str(exc))
            last_run_path = args.output / 'last-run.json'
            lr = read_json(last_run_path)
            if lr:
                lr['pipeline_ok'] = False
                lr['pipeline_error'] = str(exc)[:300]
                dump_json(last_run_path, lr)
            return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
