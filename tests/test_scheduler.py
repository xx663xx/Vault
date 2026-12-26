import json
import subprocess
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from zoneinfo import ZoneInfo

from ymexport.scheduler import due, execute
from ymexport.transport import dump_json

ZONE = ZoneInfo('Asia/Irkutsk')

def date(value):
    return datetime.fromisoformat('2026-10-' + value).replace(tzinfo=ZONE)


class ScheduleTests(unittest.TestCase):
    def test_missed_deadline_runs_on_wake(self):
        self.assertTrue(due(date('30T23:00'), date('29T20:05'), hour=20))
        self.assertTrue(due(date('31T09:00'), date('29T20:05'), hour=20))

    def test_success_after_deadline_prevents_repeated_scans(self):
        self.assertFalse(due(date('30T23:00'), date('30T20:05'), hour=20))
        self.assertFalse(due(date('31T09:00'), date('30T23:05'), hour=20))
        self.assertTrue(due(date('31T20:00'), date('30T23:05'), hour=20))

    def test_failed_attempt_has_one_hour_cooldown(self):
        self.assertFalse(due(date('30T20:30'), date('29T20:05'), date('30T20:00'), hour=20))
        self.assertTrue(due(date('30T21:00'), date('29T20:05'), date('30T20:00'), hour=20))

    def test_skipped_check_never_starts_network_script(self):
        with tempfile.TemporaryDirectory() as path:
            project = Path(path)
            dump_json(project / 'data/monitoring/last-run.json', {'updated_at': date('30T20:05').isoformat()})
            runner = Mock()
            self.assertEqual(execute(project, clock=lambda: date('30T21:00'), runner=runner), 0)
            runner.assert_not_called()
            self.assertEqual(json.loads((project / 'data/monitoring/scheduler-status.json').read_text(encoding='utf-8'))['decision'], 'not_due')

    def test_failed_scan_returns_and_retry_does_not_replace_last_success(self):
        with tempfile.TemporaryDirectory() as path:
            project = Path(path)
            dump_json(project / 'data/monitoring/last-run.json', {'updated_at': date('29T20:05').isoformat()})
            runner = Mock(return_value=SimpleNamespace(returncode=1))
            self.assertEqual(execute(project, clock=lambda: date('30T21:00'), runner=runner), 1)
            self.assertEqual(execute(project, clock=lambda: date('30T21:15'), runner=runner), 0)
            self.assertEqual(runner.call_count, 1)
            self.assertEqual(json.loads((project / 'data/monitoring/last-run.json').read_text(encoding='utf-8'))['updated_at'], date('29T20:05').isoformat())

    def test_timeout_exits_and_records_failure_without_overwriting_catalog(self):
        with tempfile.TemporaryDirectory() as path:
            project = Path(path)
            runner = Mock(side_effect=subprocess.TimeoutExpired('monitor', 1800))
            self.assertEqual(execute(project, force=True, clock=lambda: date('30T21:00'), runner=runner), 124)
            status = json.loads((project / 'data/monitoring/scheduler-status.json').read_text(encoding='utf-8'))
            self.assertEqual(status['decision'], 'failed')
            self.assertEqual(status['exit_code'], 124)
            self.assertFalse((project / 'data/monitoring/last-run.json').exists())

    def test_force_is_one_shot_with_bounded_subprocess(self):
        with tempfile.TemporaryDirectory() as path:
            runner = Mock(return_value=SimpleNamespace(returncode=0))
            self.assertEqual(execute(Path(path), force=True, clock=lambda: date('30T21:00'), runner=runner), 0)
            self.assertEqual(runner.call_args.kwargs['timeout'], 1800)
            self.assertFalse(runner.call_args.kwargs['check'])


if __name__ == '__main__':
    unittest.main()
