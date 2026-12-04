from argparse import Namespace
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from tools.sync_discipline_reports import publication_due, resolve_excel, run


class DisciplineSyncTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name).resolve()
        self.excel = self.root / 'reports.xlsx'
        self.excel.write_bytes(b'workbook-fixture')
        self.config = self.root / '.env'
        self.config.write_text('SECRET_KEY=not-to-be-used\nSANCIONES_EXCEL_PATH="reports.xlsx"\n')
        self.state = self.root / 'state.json'
        self.now = datetime.now(timezone.utc)
        self.digest = hashlib.sha256(self.excel.read_bytes()).hexdigest()
        self.previous = {'sha256': self.digest, 'school_year': '2026-2027',
                         'source_path': str(self.excel), 'published_at': self.now.isoformat()}
        self.args = Namespace(excel=None, fenicia_env=self.config, state=self.state,
                              school_year='2026-2027', identity=self.root / 'key',
                              host='example.invalid', port=50113, force=False)

    def test_reads_current_fenicia_source_each_time(self):
        self.assertEqual(resolve_excel(fenicia_env=self.config), self.excel)
        replacement = self.root / 'moved.xlsx'
        replacement.write_bytes(b'new')
        self.config.write_text('SANCIONES_EXCEL_PATH=moved.xlsx\n')
        self.assertEqual(resolve_excel(fenicia_env=self.config), replacement)

    def test_missing_source_does_not_fall_back_to_old_workbook(self):
        self.config.write_text('SANCIONES_EXCEL_PATH=unavailable.xlsx\n')
        with self.assertRaises(FileNotFoundError):
            resolve_excel(fenicia_env=self.config)
        self.config.write_text('SANCIONES_EXCEL_PUBLICAR_PATH=reports.xlsx\n')
        with self.assertRaises(ValueError):
            resolve_excel(fenicia_env=self.config)

    def test_daily_publication_and_changed_content_or_source(self):
        self.assertFalse(publication_due(self.previous, self.digest, '2026-2027', self.excel, self.now))
        self.assertTrue(publication_due(self.previous, self.digest, '2026-2027', self.excel, self.now + timedelta(days=1)))
        self.assertTrue(publication_due(self.previous, 'changed', '2026-2027', self.excel, self.now))
        self.assertTrue(publication_due(self.previous, self.digest, '2026-2027', self.root / 'other.xlsx', self.now))
        self.assertTrue(publication_due({**self.previous, 'published_at': 'invalid'}, self.digest, '2026-2027', self.excel, self.now))

    def test_no_changes_skip_upload_only_with_recent_publication(self):
        self.state.write_text(json.dumps(self.previous))
        with patch('tools.sync_discipline_reports.read_reports') as reader, patch('tools.sync_discipline_reports.subprocess.run') as ssh:
            run(self.args)
        reader.assert_not_called()
        ssh.assert_not_called()

    def test_failed_publication_does_not_mark_copy_as_checked(self):
        previous = {**self.previous, 'published_at': (self.now - timedelta(days=2)).isoformat()}
        self.state.write_text(json.dumps(previous))
        with patch('tools.sync_discipline_reports.read_reports', return_value={'reports': []}), \
             patch('tools.sync_discipline_reports.subprocess.run', side_effect=subprocess.CalledProcessError(1, 'ssh')):
            with self.assertRaises(subprocess.CalledProcessError):
                run(self.args)
        self.assertEqual(json.loads(self.state.read_text()), previous)

    def test_daily_refresh_publishes_even_without_new_reports(self):
        self.state.write_text(json.dumps({**self.previous, 'published_at': (self.now - timedelta(days=2)).isoformat()}))
        snapshot = {'reports': [], 'prepared_at': self.now.isoformat()}
        with patch('tools.sync_discipline_reports.read_reports', return_value=snapshot), \
             patch('tools.sync_discipline_reports.subprocess.run', return_value=Namespace(stdout=b'OK')) as ssh:
            run(self.args)
        self.assertEqual(json.loads(ssh.call_args.kwargs['input']), snapshot)
        self.assertEqual(json.loads(self.state.read_text())['source_path'], str(self.excel))
        self.assertGreater(datetime.fromisoformat(json.loads(self.state.read_text())['published_at']), self.now - timedelta(minutes=1))


if __name__ == '__main__':
    unittest.main()
