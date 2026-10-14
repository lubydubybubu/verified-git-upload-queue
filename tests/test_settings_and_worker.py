import os
from pathlib import Path
import unittest
from unittest import mock

from verified_upload_queue import safeio, scheduled_worker
from verified_upload_queue.settings import Settings, in_quiet_hours, parse_quiet_hours


class ScheduledWorkerTests(unittest.TestCase):
    def test_exec_worker_with_minimal_environment(self):
        calls = []
        env = {'HOME': '/home/someone', 'PATH': '/evil', 'NODE_OPTIONS': '--inspect',
               'GIT_DIR': '/elsewhere', 'VUQ_STATE_DIR': '/var/lib/q', 'VUQ_EXTRA_PATH': '/opt/node/bin',
               'TMPDIR': '/tmp/q', 'AWS_SECRET_ACCESS_KEY': 'never-forwarded'}
        scheduled_worker.main(env, execve=lambda *a: calls.append(a), python='/usr/bin/python3')
        path, argv, child = calls[0]
        self.assertEqual(path, '/usr/bin/python3')
        self.assertEqual(argv, ['/usr/bin/python3', '-m', 'verified_upload_queue', 'work'])
        self.assertNotIn('NODE_OPTIONS', child)
        self.assertNotIn('GIT_DIR', child)
        self.assertNotIn('AWS_SECRET_ACCESS_KEY', child)
        self.assertEqual(child['VUQ_STATE_DIR'], '/var/lib/q')
        self.assertEqual(child['PATH'].split(':')[0], '/opt/node/bin')
        self.assertIn('/usr/bin', child['PATH'].split(':'))
        self.assertNotIn('/evil', child['PATH'].split(':'))


class SettingsTests(unittest.TestCase):
    def test_quiet_hours_parse_and_wrap(self):
        self.assertIsNone(parse_quiet_hours(''))
        self.assertEqual(parse_quiet_hours('23-8'), (23, 8))
        for bad in ('23', '25-1', '5-5', 'x-y'):
            with self.assertRaises(ValueError):
                parse_quiet_hours(bad)
        self.assertTrue(in_quiet_hours(23, (23, 8)))
        self.assertTrue(in_quiet_hours(3, (23, 8)))
        self.assertFalse(in_quiet_hours(8, (23, 8)))
        self.assertTrue(in_quiet_hours(13, (12, 14)))
        self.assertFalse(in_quiet_hours(14, (12, 14)))
        self.assertFalse(in_quiet_hours(3, None))

    def test_environment_overrides_and_xdg_defaults(self):
        with mock.patch.dict(os.environ, {'XDG_STATE_HOME': '/xdg/state', 'XDG_CONFIG_HOME': '/xdg/config',
                                          'VUQ_GITHUB_OWNERS': 'a-org, b-user', 'VUQ_QUIET_HOURS': '22-7',
                                          'VUQ_TIMEZONE': 'Europe/Berlin', 'VUQ_GITLEAKS': '/opt/gitleaks'},
                             clear=True):
            s = Settings()
        self.assertEqual(s.state_dir, Path('/xdg/state/verified-git-upload-queue'))
        self.assertEqual(s.registry, Path('/xdg/config/verified-git-upload-queue/registry.json'))
        self.assertEqual(s.github_owners, ('a-org', 'b-user'))
        self.assertEqual(s.quiet_hours, (22, 7))
        self.assertEqual(s.timezone, 'Europe/Berlin')
        self.assertEqual(s.scanner, '/opt/gitleaks')

    def test_defaults_have_no_owner_and_no_quiet_hours(self):
        with mock.patch.dict(os.environ, {'HOME': '/home/x'}, clear=True):
            s = Settings()
        self.assertEqual(s.github_owners, ())
        self.assertIsNone(s.quiet_hours)
        self.assertEqual(s.timezone, 'UTC')


class SafeIOTests(unittest.TestCase):
    def test_forbidden_and_traversal_paths(self):
        for bad in ('../x', '/abs', 'a//b', '.env', 'config/.env.local', 'id_rsa.pem', 'api_key.txt',
                    'logs/app.txt', 'secrets.json', '.git/config', 'a\\b', ''):
            with self.subTest(bad=bad), self.assertRaises(safeio.SafeError):
                safeio.validate_path(bad)
        for good in ('src/app.py', 'package.json', 'README.md', 'docs/guide-1.md'):
            self.assertEqual(safeio.validate_path(good), good)

    def test_decode_snapshot_rejects_hash_mismatch(self):
        import base64
        import json
        raw = json.dumps({'a.py': {'content': base64.b64encode(b'x').decode(), 'sha256': '0' * 64}})
        with self.assertRaises(safeio.SafeError):
            safeio.decode_snapshot(raw, ['a.py'])


if __name__ == '__main__':
    unittest.main()
