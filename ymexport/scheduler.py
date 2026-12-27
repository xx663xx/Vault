"""Short-lived cross-platform scheduler entry point; no daemon, tray icon, or polling loop."""
from __future__ import annotations

import argparse
import logging
import os
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

from .logging_utils import configure_logging, rotate_file_logs
from .paths import PROJECT_ROOT, configured_timezone, local_timezone
from .platform_utils import file_lock, hidden_subprocess_kwargs, safe_umask, send_os_notification
from .storage import read_json
from .transport import dump_json

logger = logging.getLogger("ymexport.scheduler")
RETRY_SECONDS = 3600
NOTIFY_COOLDOWN_SECONDS = 24 * 3600


def parse_time(value):
    if not value:
        return None
    timestamp = datetime.fromisoformat(value)
    if timestamp.tzinfo is None:
        raise ValueError('Дата должна содержать часовой пояс.')
    return timestamp


def due(now, last_success, last_attempt=None, *, hour=18, minute=0, tz=None):
    """One successful scan since the most recent daily deadline is enough."""
    zone = tz or now.tzinfo or local_timezone()
    local = now.astimezone(zone)
    deadline = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if local < deadline:
        deadline -= timedelta(days=1)
    if last_success and last_success >= deadline:
        return False
    return not last_attempt or (now - last_attempt).total_seconds() >= RETRY_SECONDS


def _schedule_time(monitoring_dir: Path) -> tuple[int, int]:
    cfg = read_json(monitoring_dir / 'restore-config.json')
    if 'schedule_hour' in cfg:
        hour = max(0, min(23, int(cfg.get('schedule_hour', 18))))
        minute = max(0, min(59, int(cfg.get('schedule_minute', 0))))
        return hour, minute
    return 18, 0


def _maybe_notify_failure(
    status: dict,
    current: datetime,
    result: int,
    notifier=send_os_notification,
    *,
    project: Path | None = None,
) -> dict:
    failures = int(status.get('consecutive_failures') or 0)
    if result in (0, 42):
        if result == 0:
            status['consecutive_failures'] = 0
            status.pop('last_error_alert', None)
        return status
    failures += 1
    status['consecutive_failures'] = failures
    token_expired = result == 41
    if not token_expired and failures < 2:
        return status
    last_notified = parse_time(status.get('last_notified_at'))
    if last_notified and (current - last_notified).total_seconds() < NOTIFY_COOLDOWN_SECONDS:
        return status
    msg = (
        'Нужно заново войти в аккаунт Яндекс Музыки, потому что старый токен перестал работать. '
        'Открой Vault.command / Vault.cmd или выполни: python3 -m ymexport login'
        if token_expired
        else f'Мониторинг музыки не смог обновиться {failures} раз подряд. Проверь data/monitoring/scheduled-run.log.'
    )
    status['last_error_alert'] = msg
    sent = bool(notifier('Мониторинг Яндекс Музыки', msg))
    try:
        from .pipeline import load_restore_config
        from .telegram_notify import notify_critical_error

        base = Path(project) if project is not None else PROJECT_ROOT
        cfg_path = base / 'data' / 'monitoring' / 'restore-config.json'
        creds_path = base / '.local' / 'telegram-bot.json'
        tg_state_path = base / 'data' / 'monitoring' / 'telegram-state.json'
        cfg = load_restore_config(cfg_path)
        sent = notify_critical_error(
            'token_expired' if token_expired else 'scheduler_failed',
            msg,
            config=cfg,
            creds_path=creds_path,
            state_path=tg_state_path,
        ) or sent
    except Exception as exc:
        logger.warning('Не удалось отправить критическое уведомление в Telegram: %s', exc)
    if sent:
        status['last_notified_at'] = current.isoformat()
    return status


def execute(project=PROJECT_ROOT, force=False, clock=None, runner=subprocess.run, notifier=send_os_notification):
    project = Path(project)
    output = project / 'data' / 'monitoring'
    output.mkdir(parents=True, exist_ok=True, mode=0o700)
    tz, _ = configured_timezone(output / 'restore-config.json')
    try:
        with file_lock(output / '.scheduler.lock'):
            current = (clock or (lambda: datetime.now(tz)))()
            last = read_json(output / 'last-run.json')
            status_path = output / 'scheduler-status.json'
            previous = read_json(status_path)
            success = parse_time(last.get('updated_at'))
            attempted = parse_time(previous.get('last_attempt'))
            hour, minute = _schedule_time(output)
            if not force and not due(current, success, attempted, hour=hour, minute=minute, tz=current.tzinfo or tz):
                dump_json(status_path, {**previous, 'last_check': current.isoformat(), 'decision': 'not_due',
                                        'last_success': success.isoformat() if success else None})
                return 0
            status = {**previous, 'last_check': current.isoformat(), 'last_attempt': current.isoformat(),
                      'decision': 'running', 'pid': os.getpid()}
            for field in ('finished_at', 'exit_code'):
                status.pop(field, None)
            dump_json(status_path, status)
            log_path = output / 'scheduled-run.log'
            # Rotate previous scheduled logs (keep last 6 runs) so earlier errors remain inspectable.
            rotate_file_logs(log_path, keep=6)
            with log_path.open('w', encoding='utf-8') as log:
                log.write('Начало проверки: ' + current.isoformat() + '\n')
                log.flush()
                try:
                    completed = runner(
                        [sys.executable, '-u', '-m', 'ymexport.monitor'],
                        cwd=project, stdout=log, stderr=subprocess.STDOUT,
                        timeout=1800, check=False, **hidden_subprocess_kwargs(),
                    )
                    result = completed.returncode
                except subprocess.TimeoutExpired:
                    log.write('\nПроверка остановлена по лимиту 30 минут. Следующая попытка позднее.\n')
                    result = 124
                except OSError as exc:
                    log.write('\nНе удалось запустить проверку: ' + str(exc) + '\n')
                    result = 1
            finished = (clock or (lambda: datetime.now(tz)))()
            latest = read_json(output / 'last-run.json')
            final_status = {
                **status,
                'decision': 'success' if result == 0 else ('skipped_busy' if result == 42 else 'failed'),
                'finished_at': finished.isoformat(),
                'exit_code': result,
                'last_success': latest.get('updated_at'),
            }
            _maybe_notify_failure(final_status, finished, result, notifier=notifier, project=project)
            dump_json(status_path, final_status)
            return result
    except BlockingIOError:
        return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description='Запуск проверки музыки по расписанию, если она нужна.')
    parser.add_argument('--force', action='store_true', help='Однократная проверка без учета срока')
    args = parser.parse_args(argv)
    safe_umask(0o077)
    configure_logging()
    try:
        return execute(force=args.force)
    except (OSError, ValueError) as exc:
        print('Ошибка планировщика: ' + str(exc), file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
