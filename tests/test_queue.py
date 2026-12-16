import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from verified_upload_queue import engine as q
from verified_upload_queue.settings import Settings


def make_settings():
    return Settings(timezone='Asia/Seoul', quiet_hours=(23, 8), github_owners=('example-org',),
                    gh='gh', node='node', commit_name='Test Queue', commit_email='queue@example.invalid')


class QueueTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source = self.root / 'source'
        self.source.mkdir()
        self.bare = self.root / 'remote.git'
        self.git(self.source, 'init', '-b', 'main')
        self.git(self.source, 'config', 'user.name', 'Test')
        self.git(self.source, 'config', 'user.email', 'test@localhost')
        (self.source / 'a.py').write_text('x = 1\n')
        (self.source / 'README.md').write_text('docs\n')
        self.git(self.source, 'add', '.')
        self.git(self.source, 'commit', '-m', 'initial')
        self.git(self.root, 'clone', '--bare', str(self.source), str(self.bare))
        self.git(self.source, 'remote', 'add', 'origin', str(self.bare))
        self.config = {'p': {'repo': str(self.source), 'root': str(self.source), 'adapter': 'local',
            'remote': str(self.bare), 'github': 'example-org/test', 'files': ['a.py', 'README.md'],
            'additions': [], 'reviewed_hashes': {}}}
        self.registry = self.root / 'registry.json'
        self.save_config()
        self.engine = q.Queue(self.registry, self.root / 'state', scanner='/bin/true',
                              metadata=lambda c: True, test_transport=True, settings=make_settings())
    def save_config(self):
        self.registry.write_text(json.dumps(self.config))
    def git(self, root, *args):
        return subprocess.check_output(['git', '-C', str(root), *args], stderr=subprocess.DEVNULL).decode().strip()
    def head(self):
        return self.git(self.bare, 'rev-parse', 'main')
    def test_complete_freezes_and_deduplicates_without_push(self):
        before = self.head()
        (self.source / 'a.py').write_text('x = 2\n')
        job = self.engine.complete('p', 'verified change')
        self.assertEqual(job, self.engine.complete('p', 'verified change'))
        (self.source / 'a.py').write_text('x = 3\n')
        record = self.engine.record(job)
        self.assertEqual(record['base'], before)
        self.assertEqual((self.root / 'state' / job / 'snapshot' / 'a.py').read_text(), 'x = 2\n')
        self.assertEqual(self.head(), before)
        self.assertEqual(len(self.engine.status()), 1)
        self.assertEqual((self.root / 'state').stat().st_mode & 0o777, 0o700)

    def test_stale_local_source_refuses_external_remote_update(self):
        external = self.root / 'external'
        self.git(self.root, 'clone', str(self.bare), str(external))
        self.git(external, 'config', 'user.name', 'Test')
        self.git(external, 'config', 'user.email', 'test@localhost')
        (external / 'a.py').write_text('x = 77\n')
        self.git(external, 'commit', '-am', 'external update')
        self.git(external, 'push', 'origin', 'main')
        before = self.head()
        (self.source / 'a.py').write_text('x = 2\n')
        with self.assertRaisesRegex(q.Stop, 'source-head'):
            self.engine.complete('p', 'stale completion')
        self.assertEqual(self.engine.status(), [])
        self.assertEqual(self.head(), before)

    def test_repeated_verified_delivery_accepts_unchanged_source_head(self):
        source_head = self.git(self.source, 'rev-parse', 'HEAD')
        index = (self.source / '.git' / 'index').read_bytes()
        for value in (2, 3, 4):
            (self.source / 'a.py').write_text(f'x = {value}\n')
            job = self.engine.complete('p', f'verified {value}')
            self.assertEqual(self.engine.record(job).get('source_head'), source_head)
            self.engine.work()
            self.assertEqual(self.engine.record(job)['status'], 'delivered')
            self.assertEqual(self.git(self.bare, 'show', 'main:a.py'), f'x = {value}')
            self.assertEqual(self.git(self.source, 'rev-parse', 'HEAD'), source_head)
            self.assertEqual((self.source / '.git' / 'index').read_bytes(), index)
            self.assertEqual((self.source / 'a.py').read_text(), f'x = {value}\n')
        before = self.head()
        job = self.engine.complete('p', 'verified nochange after delivery')
        self.engine.work()
        self.assertEqual(self.engine.record(job)['status'], 'nochange')
        self.assertEqual(self.head(), before)

    def test_delivery_preserves_registry_provenance_for_next_expansion(self):
        (self.source / 'a.py').write_text('x = 2\n')
        original_registry = self.registry.read_bytes()
        source_head = self.git(self.source, 'rev-parse', 'HEAD')
        index = (self.source / '.git' / 'index').read_bytes()
        old = self.engine.complete('p', 'old config')
        self.engine.work()
        self.assertEqual(self.engine.record(old)['status'], 'delivered')
        self.config['p']['files'].append('b.py')
        self.config['p']['additions'].append('b.py')
        self.save_config()
        (self.source / 'b.py').write_text('b = 3\n')
        new = self.engine.complete('p', 'expanded config')
        self.engine.work()
        self.assertEqual(self.engine.record(new)['status'], 'delivered')
        self.assertEqual(self.head(), self.engine.record(new)['candidate'])
        self.assertEqual(self.git(self.bare, 'show', 'main:b.py'), 'b = 3')
        self.assertEqual(self.git(self.source, 'rev-parse', 'HEAD'), source_head)
        self.assertEqual((self.source / '.git' / 'index').read_bytes(), index)
        provenance = self.root / 'state' / old / 'registry.json'
        self.assertEqual(provenance.read_bytes(), original_registry)
        self.assertEqual(q.digest(provenance.read_bytes()), self.engine.record(old)['registry_hash'])

    def delivered_then_expanded(self):
        (self.source / 'a.py').write_text('x = 2\n')
        job = self.engine.complete('p', 'verified original config')
        self.engine.work()
        self.assertEqual(self.engine.record(job)['status'], 'delivered')
        self.config['p']['files'].append('b.py')
        self.config['p']['additions'].append('b.py')
        self.save_config()
        (self.source / 'b.py').write_text('b = 3\n')
        return job

    def assert_completion_rejected(self, code, project='p'):
        before = self.head()
        records = {p.name: (p / 'record.json').read_bytes()
                   for p in self.engine.state.iterdir() if (p / 'record.json').exists()}
        with self.assertRaisesRegex(q.Stop, '^' + code + '$'):
            self.engine.complete(project, 'must be rejected')
        self.assertEqual(self.head(), before)
        self.assertEqual({p.name: (p / 'record.json').read_bytes()
                          for p in self.engine.state.iterdir() if (p / 'record.json').exists()}, records)

    def test_changed_registry_rejects_tampered_historical_config(self):
        job = self.delivered_then_expanded()
        provenance = self.engine.state / job / 'registry.json'
        original = json.loads(provenance.read_bytes())
        for key, value in [('files', ['a.py']), ('root', '/foreign'),
                           ('reviewed_hashes', {'a.py': ['0' * 64]})]:
            with self.subTest(key=key):
                altered = json.loads(json.dumps(original))
                altered['p'][key] = value
                provenance.write_bytes(q.encoded(altered))
                self.assert_completion_rejected('historical-registry')

    def test_changed_registry_rejects_tampered_historical_manifest(self):
        job = self.delivered_then_expanded()
        record = self.engine.record(job)
        record['hashes'].pop('README.md')
        self.engine.save(job, record)  # Valid record checksum, invalid immutable job ID.
        self.assert_completion_rejected('integrity')

    def test_changed_registry_rejects_tampered_historical_snapshot(self):
        job = self.delivered_then_expanded()
        (self.engine.state / job / 'snapshot' / 'a.py').write_text('x = 99\n')
        self.assert_completion_rejected('integrity')

    def test_changed_registry_rejects_foreign_repo_and_root(self):
        import shutil
        self.delivered_then_expanded()
        foreign = self.root / 'foreign-source'
        shutil.copytree(self.source, foreign)
        # Even identical source HEAD, index, remote and worktree cannot migrate
        # a delivered baseline to another registered source location.
        self.config['p'].update(repo=str(foreign), root=str(foreign))
        self.save_config()
        self.assert_completion_rejected('historical-identity')

    def test_changed_registry_rejects_foreign_remote_with_same_commit(self):
        self.delivered_then_expanded()
        foreign = self.root / 'foreign.git'
        self.git(self.root, 'clone', '--bare', str(self.bare), str(foreign))
        self.config['p']['remote'] = str(foreign)
        self.git(self.source, 'remote', 'set-url', 'origin', str(foreign))
        self.save_config()
        self.assert_completion_rejected('historical-identity')
        self.assertEqual(self.git(foreign, 'rev-parse', 'main'), self.head())

    def test_changed_registry_rejects_foreign_github_identity(self):
        self.delivered_then_expanded()
        self.config['p']['github'] = 'example-org/other'
        self.save_config()
        self.assert_completion_rejected('historical-identity')

    def test_changed_registry_rejects_foreign_project(self):
        self.delivered_then_expanded()
        self.config['other'] = self.config.pop('p')
        self.save_config()
        self.assert_completion_rejected('source-head', 'other')

    def test_changed_registry_rejects_wrong_source_head(self):
        self.delivered_then_expanded()
        self.git(self.source, 'commit', '-am', 'independent local change')
        self.assert_completion_rejected('source-head')

    def test_changed_registry_rejects_external_remote_change(self):
        self.delivered_then_expanded()
        external = self.root / 'external'
        self.git(self.root, 'clone', str(self.bare), str(external))
        self.git(external, 'config', 'user.name', 'Test')
        self.git(external, 'config', 'user.email', 'test@localhost')
        (external / 'a.py').write_text('x = 77\n')
        self.git(external, 'commit', '-am', 'external update')
        self.git(external, 'push', 'origin', 'main')
        self.assert_completion_rejected('source-head')

    def test_registry_provenance_missing_or_tampered_fails_closed(self):
        job = self.delivered_then_expanded()
        provenance = self.engine.state / job / 'registry.json'
        raw = provenance.read_bytes()
        provenance.unlink()
        self.assert_completion_rejected('historical-registry')
        # An unbound guessed/edited historical registry must not be accepted.
        provenance.write_bytes(raw + b' ')
        self.assert_completion_rejected('historical-registry')

    def test_current_pending_validation_does_not_use_historical_config(self):
        (self.source / 'a.py').write_text('x = 2\n')
        job = self.engine.complete('p', 'queued old config')
        self.config['p']['files'].append('b.py')
        self.config['p']['additions'].append('b.py')
        self.save_config()
        (self.source / 'b.py').write_text('b = 3\n')
        before = self.head()
        self.engine.work()
        self.assertEqual(self.head(), before)
        self.assertEqual(self.engine.record(job)['status'], 'blocked')
        self.assertEqual(self.engine.record(job)['error'], 'integrity')

    def test_local_record_requires_valid_source_head(self):
        job = self.engine.complete('p', 'verified')
        original = self.engine.record(job)
        for value in (None, '', 'unknown'):
            with self.subTest(source_head=value):
                record = dict(original, source_head=value)
                frozen = {k: record[k] for k in ('project', 'registry_hash', 'base', 'source_head', 'hashes', 'message')}
                altered = q.digest(q.encoded(frozen))
                import shutil
                shutil.copytree(self.root / 'state' / job, self.root / 'state' / altered)
                with self.assertRaisesRegex(q.Stop, 'source-head'):
                    self.engine.validate(altered, record, *self.engine.config('p'))

    def test_changed_local_head_cannot_reuse_delivery(self):
        (self.source / 'a.py').write_text('x = 2\n')
        job = self.engine.complete('p', 'verified')
        self.engine.work()
        self.git(self.source, 'commit', '-am', 'local independent commit')
        with self.assertRaisesRegex(q.Stop, 'source-head'):
            self.engine.complete('p', 'changed head')
        self.assertEqual(len(self.engine.status()), 1)

    def test_delivery_evidence_must_be_verified_not_just_candidate(self):
        (self.source / 'a.py').write_text('x = 2\n')
        job = self.engine.complete('p', 'verified')
        self.engine.work()
        original = self.engine.record(job)
        for changes in ({'source_head': '1' * 40}, {'source_head': None},
                        {'project': 'other'}, {'status': 'verifying'}, {'message': 'tampered'}):
            with self.subTest(changes=changes):
                self.engine.save(job, dict(original, **changes))
                with self.assertRaises(q.Stop):
                    self.engine.complete('p', 'next verified')
        self.engine.save(job, original)
        record_path = self.root / 'state' / job / 'record.json'
        record = json.loads(record_path.read_text())
        record['source_head'] = '1' * 40
        record_path.write_text(json.dumps(record))
        with self.assertRaisesRegex(q.Stop, 'record-integrity'):
            self.engine.complete('p', 'next verified')
        self.engine.save(job, original)
        snapshot = self.root / 'state' / job / 'snapshot' / 'a.py'
        snapshot.write_text('x = 99\n')
        with self.assertRaisesRegex(q.Stop, 'integrity'):
            self.engine.complete('p', 'next verified')

    def test_worker_frozen_upload_and_source_untouched(self):
        (self.source / 'a.py').write_text('x = 2\n')
        job = self.engine.complete('p', 'verified')
        (self.source / 'a.py').write_text('x = 3\n')
        before = self.git(self.source, 'status', '--porcelain=v1')
        source_head = self.git(self.source, 'rev-parse', 'HEAD')
        self.engine.work()
        self.assertEqual(self.engine.record(job)['status'], 'delivered')
        self.assertEqual(self.git(self.bare, 'show', 'main:a.py'), 'x = 2')
        self.assertEqual(self.git(self.source, 'status', '--porcelain=v1'), before)
        self.assertEqual(self.git(self.source, 'rev-parse', 'HEAD'), source_head)
        self.assertEqual((self.source / 'a.py').read_text(), 'x = 3\n')

    def test_crash_after_push_recovers_without_duplicate(self):
        (self.source / 'a.py').write_text('x = 2\n')
        job = self.engine.complete('p', 'verified')
        original = self.engine.push
        def crash(*args):
            original(*args)
            raise KeyboardInterrupt()
        self.engine.push = crash
        with self.assertRaises(KeyboardInterrupt):
            self.engine.work()
        candidate = self.engine.record(job)['candidate']
        self.assertEqual(candidate, self.head())
        self.engine.push = lambda *args: self.fail('duplicate push')
        self.engine.work()
        self.assertEqual(self.engine.record(job)['status'], 'delivered')
        self.assertEqual(self.git(self.bare, 'rev-list', '--count', 'main'), '2')

    def test_blocked_registry_alert_deferred_and_deduplicated(self):
        import contextlib
        import io
        import datetime
        job = self.engine.complete('p', 'verified')
        self.config['p']['reviewed_hashes'] = {'unused': '0' * 64}
        self.save_config()
        self.engine.clock = lambda: datetime.datetime(2026, 1, 1, 16, tzinfo=datetime.timezone.utc).timestamp()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.engine.work()
            self.engine.work()
        self.assertEqual(out.getvalue(), '')
        self.assertEqual(self.engine.record(job)['status'], 'blocked')
        self.engine.clock = lambda: datetime.datetime(2026, 1, 2, 1, tzinfo=datetime.timezone.utc).timestamp()
        with contextlib.redirect_stdout(out):
            self.engine.work()
            self.engine.work()
        self.assertEqual(len(out.getvalue().splitlines()), 1)
        self.assertNotIn('verified', out.getvalue())

    def test_network_push_retries_capped_but_auth_never_retries(self):
        (self.source / 'a.py').write_text('x = 2\n')
        job = self.engine.complete('p', 'verified')
        calls = []
        def fail(*args):
            calls.append(1)
            raise q.Network('network')
        self.engine.push = fail
        now = [1800000000]
        self.engine.clock = lambda: now[0]
        for attempt in range(3):
            self.engine.work()
            now[0] += 10000
        self.assertEqual(len(calls), 3)
        self.assertEqual(self.engine.record(job)['status'], 'blocked')
        self.engine.work()
        self.assertEqual(len(calls), 3)
        (self.source / 'a.py').write_text('x = 3\n')
        second = self.engine.complete('p', 'second verified')
        def auth(*args):
            calls.append(1)
            raise q.Stop('auth')
        self.engine.push = auth
        self.engine.work()
        self.engine.work()
        self.assertEqual(len(calls), 4)
        self.assertEqual(self.engine.record(second)['status'], 'blocked')

    def test_exact_hash_fixture_exception_never_exempts_changed_secret(self):
        content = b'password = "synthetic-fixture"\n'
        (self.source / 'a.py').write_bytes(content)
        self.config['p']['reviewed_hashes'] = {'a.py': [q.digest(content.rstrip(b'\n'))]}
        self.save_config()
        job = self.engine.complete('p', 'fixture reviewed')
        self.assertEqual(self.engine.record(job)['status'], 'queued')
        (self.source / 'a.py').write_text('password = "different-unreviewed-value"\n')
        with self.assertRaises(Exception):
            self.engine.complete('p', 'not safe')
        self.engine.scanner = '/bin/false'
        (self.source / 'a.py').write_bytes(content)
        with self.assertRaises(Exception):
            self.engine.complete('p', 'scanner must still block')

    def test_candidate_corruption_cannot_invent_delivery(self):
        (self.source / 'a.py').write_text('x = 2\n')
        job = self.engine.complete('p', 'verified')
        r = self.engine.record(job)
        r.update(candidate=r['base'], status='prepared')
        self.engine.save(job, r)
        self.engine.work()
        self.assertEqual(self.engine.record(job)['status'], 'blocked')

    def test_crash_before_commit_persistence_reuses_same_commit(self):
        (self.source / 'a.py').write_text('x = 2\n')
        job = self.engine.complete('p', 'verified')
        original = self.engine.save
        candidates = []
        def crash(job_id, record):
            if record['candidate']:
                candidates.append(record['candidate'])
                raise KeyboardInterrupt()
            original(job_id, record)
        self.engine.save = crash
        with self.assertRaises(KeyboardInterrupt):
            self.engine.work()
        import time
        time.sleep(1.1)
        self.engine.save = original
        self.engine.work()
        self.assertEqual(self.engine.record(job)['candidate'], candidates[0])

    def test_message_scanned_before_persisting_payload(self):
        with self.assertRaises(Exception):
            self.engine.complete('p', 'password = "unreviewed-message"')
        self.assertEqual(self.engine.status(), [])

    def test_state_symlink_parent_rejected(self):
        (self.root / 'alias').symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(Exception):
            q.Queue(self.registry, self.root / 'alias' / 'unsafe-state', scanner='/bin/true', settings=make_settings())
        self.assertFalse((self.root / 'unsafe-state').exists())

    def test_record_checksum_rejects_mutable_field_corruption(self):
        job = self.engine.complete('p', 'verified')
        path = self.root / 'state' / job / 'record.json'
        r = json.loads(path.read_text())
        r['attempts'] = -99
        path.write_text(json.dumps(r))
        with self.assertRaises(Exception):
            self.engine.record(job)

    def add_second_project(self):
        other = self.root / 'other'
        other.mkdir()
        bare = self.root / 'other.git'
        self.git(other, 'init', '-b', 'main')
        self.git(other, 'config', 'user.name', 'Test')
        self.git(other, 'config', 'user.email', 'test@localhost')
        (other / 'b.py').write_text('y = 1\n')
        self.git(other, 'add', '.')
        self.git(other, 'commit', '-m', 'initial')
        self.git(self.root, 'clone', '--bare', str(other), str(bare))
        self.git(other, 'remote', 'add', 'origin', str(bare))
        self.config['o'] = {'repo': str(other), 'root': str(other), 'adapter': 'local', 'remote': str(bare),
            'github': 'example-org/other', 'files': ['b.py'], 'additions': [], 'reviewed_hashes': {}}
        self.save_config()
        return other, bare

    def test_corrupt_record_does_not_block_other_projects(self):
        import contextlib
        import io
        other, bare = self.add_second_project()
        broken = self.engine.complete('p', 'verified nochange')
        self.engine.work()
        path = self.root / 'state' / broken / 'record.json'
        r = json.loads(path.read_text())
        r['attempts'] = -99  # Checksum fails, but the claimed project still maps to a known remote.
        path.write_text(json.dumps(r))
        (other / 'b.py').write_text('y = 2\n')
        job = self.engine.complete('o', 'verified other')
        status = {item['job']: item for item in self.engine.status()}
        self.assertEqual(status[broken]['status'], 'corrupt')
        self.assertEqual(status[job]['status'], 'queued')
        out = io.StringIO()
        self.engine.clock = lambda: 1790816400  # fixed daytime KST
        with contextlib.redirect_stdout(out):
            self.assertEqual(q.main(['work'], factory=lambda: self.engine), 1)
            self.assertEqual(q.main(['work'], factory=lambda: self.engine), 1)
        self.assertEqual(self.engine.record(job)['status'], 'delivered')
        self.assertEqual(self.git(bare, 'rev-list', '--count', 'main'), '2')
        self.assertEqual(out.getvalue(), 'Git queue: stopped (record-corrupt ' + broken[:12] + ')\n')
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(q.main(['status'], factory=lambda: self.engine), 0)

    def test_corrupt_record_holds_its_claimed_project(self):
        other, bare = self.add_second_project()
        (self.source / 'a.py').write_text('x = 2\n')
        first = self.engine.complete('p', 'first')
        path = self.root / 'state' / first / 'record.json'
        r = json.loads(path.read_text())
        r['attempts'] = -99
        path.write_text(json.dumps(r))
        (self.source / 'a.py').write_text('x = 3\n')
        second = self.engine.complete('p', 'second')
        (other / 'b.py').write_text('y = 2\n')
        job = self.engine.complete('o', 'verified other')
        before = self.head()
        for _ in range(2):
            with self.assertRaises(q.Stop):
                self.engine.work()
        self.assertEqual(self.head(), before)
        self.assertEqual(self.engine.record(second)['status'], 'queued')
        self.assertEqual(self.engine.record(job)['status'], 'delivered')

    def test_truncated_record_with_unknown_owner_holds_every_job(self):
        other, bare = self.add_second_project()
        (self.source / 'a.py').write_text('x = 2\n')
        first = self.engine.complete('p', 'first')
        (self.root / 'state' / first / 'record.json').write_text('{')
        (self.source / 'a.py').write_text('x = 3\n')
        second = self.engine.complete('p', 'second')
        (other / 'b.py').write_text('y = 2\n')
        job = self.engine.complete('o', 'verified other')
        before, other_before = self.head(), self.git(bare, 'rev-parse', 'main')
        self.assertIsNone({i['job']: i for i in self.engine.status()}[first]['project'])
        for _ in range(2):
            with self.assertRaises(q.Stop):
                self.engine.work()
        self.assertEqual(self.head(), before)
        self.assertEqual(self.git(bare, 'rev-parse', 'main'), other_before)
        self.assertEqual(self.engine.record(second)['status'], 'queued')
        self.assertEqual(self.engine.record(job)['status'], 'queued')

    def test_corrupt_record_holds_other_projects_on_the_same_remote(self):
        other, bare = self.add_second_project()
        self.config['p2'] = dict(self.config['p'])
        self.save_config()
        (self.source / 'a.py').write_text('x = 2\n')
        first = self.engine.complete('p', 'first')
        path = self.root / 'state' / first / 'record.json'
        r = json.loads(path.read_text())
        r['attempts'] = -99
        path.write_text(json.dumps(r))
        (self.source / 'a.py').write_text('x = 3\n')
        shared = self.engine.complete('p2', 'same remote')
        (other / 'b.py').write_text('y = 2\n')
        job = self.engine.complete('o', 'verified other')
        before = self.head()
        for _ in range(2):
            with self.assertRaises(q.Stop):
                self.engine.work()
        self.assertEqual(self.head(), before)
        self.assertEqual(self.engine.record(shared)['status'], 'queued')
        self.assertEqual(self.engine.record(job)['status'], 'delivered')

    def test_corrupt_record_renamed_to_other_valid_project_holds_every_job(self):
        # Reviewer reproduction: only the first job's project is renamed p -> o; the stale checksum fails.
        other, bare = self.add_second_project()
        (self.source / 'a.py').write_text('x = 2\n')
        first = self.engine.complete('p', 'first')
        path = self.root / 'state' / first / 'record.json'
        r = json.loads(path.read_text())
        r['project'] = 'o'
        path.write_text(json.dumps(r))
        (self.source / 'a.py').write_text('x = 3\n')
        second = self.engine.complete('p', 'second')
        (other / 'b.py').write_text('y = 2\n')
        job = self.engine.complete('o', 'verified other')
        before, other_before = self.head(), self.git(bare, 'rev-parse', 'main')
        for _ in range(2):
            with self.assertRaises(q.Stop):
                self.engine.work()
        self.assertEqual(self.head(), before)
        self.assertEqual(self.git(bare, 'rev-parse', 'main'), other_before)
        self.assertEqual(self.engine.record(second)['status'], 'queued')
        self.assertEqual(self.engine.record(job)['status'], 'queued')
        self.assertIsNone({i['job']: i for i in self.engine.status()}[first]['project'])

    def test_corrupt_record_owner_unprovable_after_registry_change_holds_every_job(self):
        other, bare = self.add_second_project()
        (self.source / 'a.py').write_text('x = 2\n')
        first = self.engine.complete('p', 'first')
        path = self.root / 'state' / first / 'record.json'
        r = json.loads(path.read_text())
        r['attempts'] = -99
        path.write_text(json.dumps(r))
        self.config['o']['reviewed_hashes'] = {'b.py': []}  # Registry bytes change; old registry_hash no longer current.
        self.save_config()
        (other / 'b.py').write_text('y = 2\n')
        job = self.engine.complete('o', 'verified other')
        with self.assertRaises(q.Stop):
            self.engine.work()
        self.assertEqual(self.engine.record(job)['status'], 'queued')

    def test_cli_silent_normal_and_deduplicated_redacted_fault(self):
        import contextlib
        import io
        out = io.StringIO()
        self.engine.clock = lambda: 1790816400  # fixed daytime KST
        with contextlib.redirect_stdout(out):
            self.assertEqual(q.main(['work'], factory=lambda: self.engine), 0)
            self.assertEqual(q.main(['complete', 'p', '--message', 'verified'], factory=lambda: self.engine), 0)
            self.assertEqual(q.main(['work'], factory=lambda: self.engine), 0)
        self.assertEqual(out.getvalue(), '')
        with contextlib.redirect_stdout(out):
            q.main(['complete', 'missing', '--message', 'private-value'], factory=lambda: self.engine)
            q.main(['complete', 'missing', '--message', 'private-value'], factory=lambda: self.engine)
        self.assertLessEqual(len(out.getvalue().splitlines()), 1)
        self.assertNotIn('private-value', out.getvalue())

    def test_no_completion_means_no_upload(self):
        before = self.head()
        (self.source / 'a.py').write_text('x = 99\n')
        self.engine.work()
        self.assertEqual(self.head(), before)
        self.assertEqual(self.engine.status(), [])

    def test_nochange_has_no_commit(self):
        before = self.head()
        job = self.engine.complete('p', 'verified nochange')
        self.engine.work()
        self.assertEqual(self.head(), before)
        self.assertEqual(self.engine.record(job)['status'], 'nochange')
        receipt = json.loads((self.root / 'state' / job / 'receipt.json').read_text())
        self.assertEqual(receipt['sha'], before)

    def test_multiple_jobs_same_base_conflict_not_overwrite(self):
        (self.source / 'a.py').write_text('x = 2\n')
        first = self.engine.complete('p', 'first')
        (self.source / 'a.py').write_text('x = 3\n')
        second = self.engine.complete('p', 'second')
        self.engine.work()
        self.engine.work()
        self.assertEqual(sorted(self.engine.record(j)['status'] for j in (first, second)), ['blocked', 'delivered'])
        self.assertEqual(self.git(self.bare, 'rev-list', '--count', 'main'), '2')

    def test_untracked_new_and_deleted_source_block(self):
        (self.source / 'new.py').write_text('x = 1\n')
        with self.assertRaises(Exception):
            self.engine.complete('p', 'verified')
        (self.source / 'new.py').unlink()
        (self.source / 'a.py').unlink()
        with self.assertRaises(Exception):
            self.engine.complete('p', 'verified')
        self.assertEqual(self.engine.status(), [])

    def test_tracked_private_file_blocks(self):
        (self.source / '.env').write_text('synthetic only\n')
        self.git(self.source, 'add', '.env')
        with self.assertRaises(Exception):
            self.engine.complete('p', 'verified')

    def test_source_symlink_and_traversal_block(self):
        (self.source / 'a.py').unlink()
        (self.source / 'a.py').symlink_to(self.source / 'README.md')
        with self.assertRaises(Exception):
            self.engine.complete('p', 'verified')
        self.config['p']['files'] = ['../escape.py']
        self.save_config()
        with self.assertRaises(Exception):
            self.engine.complete('p', 'verified')

    def test_cli_complete_busy_fails_without_enqueuing_work_busy_succeeds(self):
        with self.engine.lock():
            self.assertNotEqual(q.main(['complete', 'p', '--message', 'verified'],
                                       factory=lambda: self.engine), 0)
            self.assertEqual(q.main(['work'], factory=lambda: self.engine), 0)
        self.assertEqual(self.engine.status(), [])

    def test_flock_single_writer(self):
        import fcntl
        fd = os.open(self.root / 'state', os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(q.Stop):
                self.engine.complete('p', 'verified')
            with self.assertRaises(q.Stop):
                self.engine.work()
        finally:
            os.close(fd)

    def test_worker_scanner_blocks(self):
        (self.source / 'a.py').write_text('x = 2\n')
        job = self.engine.complete('p', 'verified')
        before = self.head()
        self.engine.scanner = '/bin/false'
        self.engine.work()
        self.assertEqual(self.head(), before)
        self.assertEqual(self.engine.record(job)['status'], 'blocked')

    def test_frozen_content_hash_tamper_blocks(self):
        job = self.engine.complete('p', 'verified')
        (self.root / 'state' / job / 'snapshot' / 'a.py').write_text('x = 9\n')
        self.engine.work()
        self.assertEqual(self.engine.record(job)['status'], 'blocked')

    def test_public_or_wrong_remote_block(self):
        self.engine.metadata = lambda c: False
        with self.assertRaises(Exception):
            self.engine.complete('p', 'verified')
        self.engine.metadata = lambda c: True
        self.git(self.source, 'remote', 'set-url', 'origin', '/not-the-registered-remote')
        with self.assertRaises(Exception):
            self.engine.complete('p', 'verified')

    def test_ambiguous_timeout_verifies_before_any_retry(self):
        (self.source / 'a.py').write_text('x = 2\n')
        job = self.engine.complete('p', 'verified')
        push, remote = self.engine.push, self.engine.remote
        calls = []
        def ambiguous(*args):
            calls.append(1)
            push(*args)
            def unavailable(c):
                raise q.Network('network')
            self.engine.remote = unavailable
            raise q.Network('network')
        self.engine.push = ambiguous
        now = [1800000000]
        self.engine.clock = lambda: now[0]
        self.engine.work()
        self.assertEqual(self.engine.record(job)['status'], 'verifying')
        now[0] += 10000
        self.engine.work()
        self.assertEqual(len(calls), 1)
        self.engine.remote = remote
        now[0] += 10000
        self.engine.work()
        self.assertEqual(self.engine.record(job)['status'], 'delivered')
        self.assertEqual(len(calls), 1)

    def test_crash_before_push_resumes_prepared_candidate(self):
        (self.source / 'a.py').write_text('x = 2\n')
        job = self.engine.complete('p', 'verified')
        before = self.head()
        original = self.engine.push
        def crash(*args):
            raise KeyboardInterrupt()
        self.engine.push = crash
        with self.assertRaises(KeyboardInterrupt):
            self.engine.work()
        candidate = self.engine.record(job)['candidate']
        self.assertEqual(self.head(), before)
        self.engine.push = original
        self.engine.work()
        self.assertEqual(self.head(), candidate)

    def test_unknown_push_error_blocks_no_retry(self):
        (self.source / 'a.py').write_text('x = 2\n')
        job = self.engine.complete('p', 'verified')
        calls = []
        def unknown(*args):
            calls.append(1)
            raise RuntimeError('private diagnostic never print')
        self.engine.push = unknown
        self.engine.work()
        self.engine.work()
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.engine.record(job)['status'], 'blocked')

    def test_remote_adapter_preserves_repo_only_files(self):
        self.config['p'].update(adapter='remote', files=['a.py'])
        self.save_config()
        self.engine.collector = lambda project, config: {'a.py': b'x = 2\n'}
        job = self.engine.complete('p', 'verified')
        self.engine.work()
        self.assertEqual(self.engine.record(job)['status'], 'delivered')
        self.assertEqual(self.git(self.bare, 'show', 'main:README.md'), 'docs')

    def test_reviewed_new_file_only(self):
        (self.source / 'b.py').write_text('b = 2\n')
        self.config['p']['files'].append('b.py')
        self.config['p']['additions'] = ['b.py']
        self.save_config()
        job = self.engine.complete('p', 'reviewed addition')
        self.engine.work()
        self.assertEqual(self.engine.record(job)['status'], 'delivered')
        self.assertEqual(self.git(self.bare, 'show', 'main:b.py'), 'b = 2')
        self.assertIn('?? b.py', self.git(self.source, 'status', '--porcelain'))

    def test_unscanned_source_never_written_to_durable_queue(self):
        scan = self.engine.scan
        roots = []
        def checked(root, names, config):
            roots.append(Path(root))
            self.assertNotIn(self.root / 'state', Path(root).parents)
            return scan(root, names, config)
        self.engine.scan = checked
        self.engine.complete('p', 'verified')
        self.assertGreaterEqual(len(roots), 2)

    def test_source_root_must_be_registered_repo_and_absolute(self):
        other = self.root / 'other'
        other.mkdir()
        (other / 'a.py').write_text('x = 7\n')
        (other / 'README.md').write_text('unreviewed\n')
        self.config['p']['root'] = str(other)
        self.save_config()
        with self.assertRaises(Exception):
            self.engine.complete('p', 'verified')

    def test_recovered_delivery_clears_pending_failure_marker(self):
        (self.source / 'a.py').write_text('x = 2\n')
        job = self.engine.complete('p', 'verified')
        original = self.engine.push
        def crash(*args):
            original(*args)
            raise KeyboardInterrupt()
        self.engine.push = crash
        with self.assertRaises(KeyboardInterrupt):
            self.engine.work()
        record = self.engine.record(job)
        record.update(error='network', alerted=False)
        self.engine.save(job, record)
        self.engine.clock = lambda: 1790784000  # alert deferral is independently tested
        self.engine.work()
        record = self.engine.record(job)
        self.assertEqual(record['status'], 'delivered')
        self.assertNotIn('error', record)

    def test_new_fault_after_success_is_a_new_transition(self):
        import contextlib
        import datetime
        import io
        out = io.StringIO()
        self.engine.clock = lambda: datetime.datetime(2026, 1, 2, 1, tzinfo=datetime.timezone.utc).timestamp()
        with contextlib.redirect_stdout(out):
            q.main(['complete', 'missing', '--message', 'verified'], factory=lambda: self.engine)
            q.main(['complete', 'p', '--message', 'verified'], factory=lambda: self.engine)
            q.main(['complete', 'missing', '--message', 'verified'], factory=lambda: self.engine)
        self.assertEqual(len(out.getvalue().splitlines()), 2)


class RegistryPolicyTests(unittest.TestCase):
    """Real-transport policy (test_transport=False): GitHub owner allowlist is configurable."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.registry = self.root / 'registry.json'

    def engine(self, owners):
        s = make_settings()
        s.github_owners = owners
        return q.Queue(self.registry, self.root / 'state', scanner='/bin/true', settings=s)

    def write(self, github, remote=None):
        self.registry.write_text(json.dumps({'p': {
            'adapter': 'local', 'repo': '/srv/p', 'root': '/srv/p', 'github': github,
            'remote': remote or 'https://github.com/' + github + '.git', 'files': ['a.py']}}))

    def test_owner_must_be_configured(self):
        self.write('example-org/p')
        self.assertEqual(self.engine(('example-org',)).config('p')[0]['github'], 'example-org/p')
        with self.assertRaisesRegex(q.Stop, '^remote$'):
            self.engine(('someone-else',)).config('p')
        with self.assertRaisesRegex(q.Stop, '^remote$'):
            self.engine(()).config('p')

    def test_remote_url_must_match_github_identity(self):
        self.write('example-org/p', 'https://user:pw@github.com/example-org/p.git')
        with self.assertRaisesRegex(q.Stop, '^remote$'):
            self.engine(('example-org',)).config('p')

    def test_missing_project_is_registry_error(self):
        self.write('example-org/p')
        with self.assertRaisesRegex(q.Stop, '^registry$'):
            self.engine(('example-org',)).config('nope')


class CollectorScriptTests(unittest.TestCase):
    def test_remote_collector_script_round_trip(self):
        import sys
        from verified_upload_queue import safeio
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'app').mkdir()
            (root / 'app' / 'main.py').write_text('x = 1\n')
            script = q.collector_script(str(root), ['app/main.py'])
            raw = subprocess.run([sys.executable, '-'], input=script.encode(), capture_output=True, check=True).stdout
            self.assertEqual(safeio.decode_snapshot(raw, ['app/main.py']), {'app/main.py': b'x = 1\n'})
            (root / 'link.py').symlink_to(root / 'app' / 'main.py')
            script = q.collector_script(str(root), ['link.py'])
            result = subprocess.run([sys.executable, '-'], input=script.encode(), capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(result.stdout, b'')


if __name__ == '__main__':
    unittest.main()
