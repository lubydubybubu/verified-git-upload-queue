"""Explicit completed-work upload queue.

`complete` freezes an allowlisted, scanned snapshot into a durable job.
`work` (model-free, scheduler-friendly) turns one job into a commit on top of the
expected remote base, pushes it, and verifies the remote SHA independently.
No application code is executed and the source repository is never mutated.
"""
import argparse
import contextlib
import datetime
import fcntl
import hashlib
import inspect
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
import ast
from zoneinfo import ZoneInfo

from . import safeio
from .safeio import MAX_FILE, MAX_TOTAL, SafeError
from .settings import Settings, in_quiet_hours

JOB_ID = re.compile(r'[0-9a-f]{64}')
SHA1 = re.compile(r'[0-9a-f]{40}')
PENDING = ('queued', 'prepared', 'verifying', 'retry')
REPO_ONLY = {'README.md', '.gitignore'}  # preserved from the remote base for 'remote' adapters

# Secret-like literal heuristic. Only exact reviewed line hashes may bypass it; gitleaks never.
CANDIDATE = re.compile(r'''(?ix)(?:[\w.-]*(?:secret|token|password|passwd|credential|api[_-]?key|private[_-]?key)[\w.-]*["']?\s*[:=]\s*(?:[^\n;]{0,120}?\|\|\s*)?["'`][^"'`\r\n]+["'`]|-----BEGIN\s+.*PRIVATE\s+KEY-----)''')


class Stop(Exception):
    """Terminal, non-retryable condition. `code` is a short, secret-free label."""

    def __init__(self, code='blocked'):
        self.code = code
        super().__init__(code)


class Network(Stop):
    """Possibly transient transport failure; the only retryable class."""


def digest(data):
    return hashlib.sha256(data).hexdigest()


def encoded(obj):
    return json.dumps(obj, sort_keys=True, separators=(',', ':')).encode()


def path_ok(name):
    if name != '.gitignore':
        safeio.validate_path(name)
    return name


def read(root, name):
    try:
        return safeio.read_regular(root, path_ok(name), allow_dotfile=True)
    except SafeError:
        raise Stop('path') from None


def fsync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic(path, obj):
    path = Path(path)
    fd, tmp = tempfile.mkstemp(prefix='.write-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(encoded(obj))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
        fsync_dir(path.parent)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def collector_script(root, names):
    """Read-only Python program for a 'remote' adapter collector (e.g. `ssh host python3 -`).

    It reuses the exact descriptor-based reader and prints a base64+sha256 envelope.
    """
    for name in names:
        safeio.validate_path(name)
    definitions = '\n'.join(inspect.getsource(f) for f in (safeio.validate_path, safeio.read_regular))
    return ('import os,re,stat,json,base64,hashlib,sys\nfrom pathlib import Path\n'
            'class SafeError(Exception): pass\n'
            'MAX_FILE=' + str(MAX_FILE) + '\n'
            'FORBIDDEN_COMPONENT=re.compile(' + repr(safeio.FORBIDDEN_COMPONENT.pattern) + ')\n'
            + definitions +
            '\ntry:\n result={}\n total=0\n for name in ' + repr(list(names)) + ':\n'
            '  data=read_regular(' + repr(str(root)) + ',name)\n  total+=len(data)\n'
            '  if total>' + str(MAX_TOTAL) + ': raise SafeError()\n'
            '  result[name]={"content":base64.b64encode(data).decode(),"sha256":hashlib.sha256(data).hexdigest()}\n'
            ' print(json.dumps(result))\nexcept Exception:\n sys.exit(1)\n')


class Queue:
    def __init__(self, registry=None, state=None, scanner=None, metadata=None, collector=None,
                 test_transport=False, clock=None, settings=None):
        self.settings = settings or Settings()
        self.registry = Path(registry or self.settings.registry)
        self.state = Path(state or self.settings.state_dir)
        if not self.state.is_absolute() or '..' in self.state.parts or self.state.resolve() != self.state:
            raise Stop('state-path')
        self.scanner = scanner or self.settings.scanner
        self.metadata, self.collector = metadata, collector
        self.test_transport = test_transport
        self.clock = clock or time.time
        self.state.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = self.state.lstat()
        if self.state.is_symlink() or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise Stop('state-permissions')

    # ---- infrastructure -------------------------------------------------

    @contextlib.contextmanager
    def lock(self):
        fd = os.open(self.state, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Stop('busy') from None
            yield
        finally:
            os.close(fd)

    def command(self, args, cwd=None, data=None, timestamp=None):
        env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
        env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL='/dev/null',
                   GIT_TERMINAL_PROMPT='0', GIT_OPTIONAL_LOCKS='0')
        if timestamp is not None:
            env.update(GIT_AUTHOR_DATE=str(timestamp) + ' +0000', GIT_COMMITTER_DATE=str(timestamp) + ' +0000')
        try:
            result = subprocess.run(args, cwd=cwd, input=data, env=env, capture_output=True, timeout=120)
        except subprocess.TimeoutExpired:
            raise Network('network') from None
        except OSError:
            raise Stop('command') from None
        if result.returncode:
            error = result.stderr.lower()
            if any(s in error for s in (b'authentication failed', b'permission denied', b'403', b'401',
                                        b'could not read username')):
                raise Stop('auth')
            if any(s in error for s in (b'could not resolve host', b'connection timed out', b'connection reset',
                                        b'failed to connect', b'remote end hung up')):
                raise Network('network')
            raise Stop('command')
        return result.stdout

    def git(self, root, *args, data=None, timestamp=None):
        # Hooks disabled, credentials only via the gh helper passed per command, never signed/stored.
        return self.command(['git', '-c', 'core.hooksPath=/dev/null', '-c', 'credential.helper=',
                             '-c', 'credential.helper=!' + self.settings.gh + ' auth git-credential',
                             '-c', 'commit.gpgSign=false', '-C', str(root), *args], data=data, timestamp=timestamp)

    # ---- registry -------------------------------------------------------

    def config(self, project, raw=None):
        if raw is None:
            raw = self.registry.read_bytes()
        try:
            c = json.loads(raw)[project]
            if c['adapter'] not in ('local', 'remote'):
                raise Stop('registry')
            for key in ('root', 'repo'):
                p = Path(c[key])
                if not p.is_absolute() or '..' in p.parts:
                    raise Stop('registry-path')
            names = c['files']
        except (KeyError, TypeError, ValueError):
            raise Stop('registry') from None
        if c['adapter'] == 'local' and c['root'] != c['repo']:
            raise Stop('registry-path')
        if not names or len(names) != len(set(names)):
            raise Stop('registry')
        try:
            for n in names:
                path_ok(n)
        except SafeError:
            raise Stop('registry-path') from None
        if not set(c.get('additions', [])).issubset(names):
            raise Stop('registry')
        if not self.test_transport:
            owner = c['github'].split('/')[0] if isinstance(c.get('github'), str) else None
            if (owner not in self.settings.github_owners or
                    not re.fullmatch(r'[A-Za-z0-9-]+/[A-Za-z0-9_.-]+', c['github']) or
                    c['remote'] != 'https://github.com/' + c['github'] + '.git'):
                raise Stop('remote')
        return c, digest(raw)

    def historical_config(self, job, r, c):
        # Each job pins the exact registry bytes it was accepted under (registry.json,
        # bound by the immutable registry_hash inside the job ID). Without that file,
        # only the identical current registry is acceptable: never guess history.
        provenance = self.state / job / 'registry.json'
        if provenance.exists() or provenance.is_symlink():
            raw = read(self.state / job, 'registry.json')
        else:
            raw = self.registry.read_bytes()
        if digest(raw) != r['registry_hash']:
            raise Stop('historical-registry')
        old, registry_hash = self.config(r['project'], raw)
        if any(old.get(key) != c.get(key) for key in ('adapter', 'repo', 'root', 'github', 'remote')):
            raise Stop('historical-identity')
        return old, registry_hash

    # ---- remote facts ---------------------------------------------------

    def private(self, c):
        if self.metadata:
            ok = self.metadata(c)
        elif not self.settings.require_private:
            ok = True
        else:
            info = json.loads(self.command([self.settings.gh, 'api', 'repos/' + c['github']]))
            ok = info.get('private') is True and info.get('full_name') == c['github']
        if ok is not True:
            raise Stop('private')

    def remote(self, c):
        out = self.git(self.state, 'ls-remote', '--exit-code', c['remote'], 'refs/heads/main').decode().strip()
        if not re.fullmatch(r'[0-9a-f]{40}\s+refs/heads/main', out):
            raise Stop('remote')
        return out.split()[0]

    # ---- scanning -------------------------------------------------------

    def scan(self, root, names, c):
        """Heuristic + syntax check per file, then gitleaks over the whole directory."""
        for name in names:
            try:
                text = read(root, name).decode('utf-8')
            except UnicodeError:
                raise Stop('encoding') from None
            hashes = set(c.get('reviewed_hashes', {}).get(name, []))
            safe = '\n'.join('' if digest(line.encode()) in hashes else line for line in text.splitlines())
            if CANDIDATE.search(safe):
                raise Stop('secret')
            try:
                if name.endswith('.py'):
                    ast.parse(text, filename=name)
                elif name.endswith(('.js', '.mjs', '.cjs')):
                    env = dict(os.environ)
                    env.pop('NODE_OPTIONS', None)
                    safeio.run([self.settings.node, '--check', str(Path(root) / name)], env=env)
            except (SyntaxError, SafeError):
                raise Stop('syntax') from None
        # Never mask, configure away or exempt the gitleaks scan of the original bytes.
        try:
            safeio.run([self.scanner, 'dir', str(root), '--redact=100', '--no-banner', '--exit-code=1'])
        except SafeError:
            raise Stop('secret-scan') from None

    # ---- records --------------------------------------------------------

    def record(self, job):
        if not JOB_ID.fullmatch(job):
            raise Stop('record')
        r = json.loads(read(self.state / job, 'record.json'))
        checksum = r.pop('record_hash', None)
        if checksum != digest(encoded(r)):
            raise Stop('record-integrity')
        return r

    @staticmethod
    def _summary(job, r):
        return {'project': r['project'], 'job': job, 'status': r['status'],
                'sha': r.get('candidate') or (r['base'] if r['status'] == 'nochange' else None)}

    def verified_owner(self, job):
        """Project of a corrupt record, only when provable: its frozen fields must hash to the job ID and its
        registry_hash must equal the current registry's, so the current registry gives its true remote."""
        try:
            r = json.loads(read(self.state / job, 'record.json'))
            frozen = {k: r[k] for k in ('project', 'registry_hash', 'base', 'source_head', 'hashes', 'message')}
            if digest(encoded(frozen)) != job or r['registry_hash'] != digest(self.registry.read_bytes()):
                return None
        except Exception:
            return None
        return r['project'] if isinstance(r['project'], str) else None

    def remote_of(self, project):
        """Remote a project's jobs push to under the current registry, or None if it cannot be determined."""
        if not isinstance(project, str):
            return None
        try:
            return self.config(project)[0]['remote']
        except Exception:
            return None

    def status(self):
        """One unreadable record must not hide or block every other job: it is reported as 'corrupt'."""
        items = []
        for p in sorted(self.state.iterdir()):
            if not JOB_ID.fullmatch(p.name):
                continue
            try:
                items.append(self._summary(p.name, self.record(p.name)))
            except Exception as error:
                items.append({'project': self.verified_owner(p.name), 'job': p.name, 'status': 'corrupt',
                              'sha': None, 'error': error.code if isinstance(error, Stop) else 'record-unreadable'})
        return items

    def receipt(self, job, r):
        atomic(self.state / job / 'receipt.json', self._summary(job, r))

    def save(self, job, r):
        if r['status'] in ('delivered', 'nochange'):
            r.pop('error', None)
        atomic(self.state / job / 'record.json', dict(r, record_hash=digest(encoded(r))))
        self.receipt(job, r)

    # ---- validation of frozen jobs ---------------------------------------

    def validate(self, job, r, c, registry_hash):
        if c['adapter'] == 'local' and (not isinstance(r.get('source_head'), str) or
                                        not SHA1.fullmatch(r['source_head'])):
            raise Stop('source-head')
        frozen = {k: r[k] for k in ('project', 'registry_hash', 'base', 'source_head', 'hashes', 'message')}
        if digest(encoded(frozen)) != job or registry_hash != r['registry_hash']:
            raise Stop('integrity')
        if set(r['hashes']) != set(c['files']):
            raise Stop('manifest')
        snapshot = self.state / job / 'snapshot'
        total = 0
        for n, h in r['hashes'].items():
            data = read(snapshot, n)
            total += len(data)
            if digest(data) != h:
                raise Stop('integrity')
        if total > MAX_TOTAL:
            raise Stop('size')
        self.scan(snapshot, c['files'], c)
        if r['candidate']:
            self.verify_candidate(job, r, c)

    def tree(self, objects, sha):
        entries = {}
        for entry in self.git(objects, 'ls-tree', '-rz', sha).split(b'\0'):
            if not entry:
                continue
            meta, name = entry.split(b'\t')
            mode, kind, blob = meta.decode().split()
            try:
                name = path_ok(name.decode())
            except SafeError:
                raise Stop('tree-path') from None
            if kind != 'blob' or mode not in ('100644', '100755'):
                raise Stop('tree-path')
            entries[name] = (mode, blob)
        return entries

    def allowed(self, c):
        return set(c['files']) | (REPO_ONLY if c['adapter'] == 'remote' else set())

    def verify_candidate(self, job, r, c):
        """Re-derive everything about a stored candidate commit; never trust the field alone."""
        objects = self.state / job / 'objects'
        sha = r['candidate']
        if not isinstance(sha, str) or not SHA1.fullmatch(sha) or sha == r['base']:
            raise Stop('candidate')
        if self.git(objects, 'show', '-s', '--format=%P', sha).decode().strip() != r['base']:
            raise Stop('candidate')
        if self.git(objects, 'show', '-s', '--format=%B', sha).decode().rstrip('\n') != r['message']:
            raise Stop('candidate')
        before, after = self.tree(objects, r['base']), self.tree(objects, sha)
        if set(after) != set(before) | set(c['files']) or set(before) - self.allowed(c):
            raise Stop('candidate')
        with tempfile.TemporaryDirectory(prefix='queue-verify-') as tmp:
            root, total = Path(tmp), 0
            for name, (mode, blob) in after.items():
                if mode != before.get(name, ('100644', None))[0]:
                    raise Stop('candidate')
                size = int(self.git(objects, 'cat-file', '-s', blob))
                total += size
                if size > MAX_FILE or total > MAX_TOTAL:
                    raise Stop('size')
                content = self.git(objects, 'cat-file', 'blob', blob)
                if name in r['hashes']:
                    if digest(content) != r['hashes'][name]:
                        raise Stop('candidate')
                elif before[name] != after[name]:
                    raise Stop('candidate')
                dest = root / name
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(content)
            self.scan(root, list(after), c)

    # ---- worker ---------------------------------------------------------

    def prepare(self, job, r, c):
        """Build the candidate commit in a private bare repo; source repo is untouched."""
        objects = self.state / job / 'objects'
        if not objects.exists():
            self.git(self.state / job, 'init', '--bare', str(objects))
        self.git(objects, 'fetch', '--no-tags', c['remote'], 'refs/heads/main')
        if self.git(objects, 'rev-parse', 'FETCH_HEAD').decode().strip() != r['base']:
            raise Stop('divergence')
        entries = self.tree(objects, r['base'])
        allowed = self.allowed(c)
        if set(entries) - allowed or set(c['files']) - set(entries) - set(c.get('additions', [])):
            raise Stop('tree-manifest')
        self.git(objects, 'read-tree', r['base'])
        with tempfile.TemporaryDirectory(prefix='queue-scan-') as tmp:
            root, total = Path(tmp), 0
            for name in sorted(allowed):
                if name in r['hashes']:
                    content = read(self.state / job / 'snapshot', name)
                elif name in entries:
                    content = self.git(objects, 'cat-file', 'blob', entries[name][1])
                else:
                    continue
                total += len(content)
                if len(content) > MAX_FILE or total > MAX_TOTAL:
                    raise Stop('size')
                dest = root / name
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(content)
                blob = self.git(objects, 'hash-object', '-w', '--stdin', data=content).decode().strip()
                mode = entries.get(name, ('100644', None))[0]
                self.git(objects, 'update-index', '--add', '--cacheinfo', mode, blob, name)
            self.scan(root, sorted(allowed & set(entries) | set(c['files'])), c)
        tree = self.git(objects, 'write-tree').decode().strip()
        if tree == self.git(objects, 'rev-parse', r['base'] + '^{tree}').decode().strip():
            return None
        # Fixed timestamps: a replay before persistence reproduces the exact same commit.
        s = self.settings
        return self.git(objects, '-c', 'user.name=' + s.commit_name, '-c', 'user.email=' + s.commit_email,
                        'commit-tree', tree, '-p', r['base'], data=(r['message'] + '\n').encode(),
                        timestamp=r['created']).decode().strip()

    def push(self, job, r, c):
        self.git(self.state / job / 'objects', 'push', c['remote'], r['candidate'] + ':refs/heads/main')

    def quiet(self):
        tz = ZoneInfo(self.settings.timezone)
        hour = datetime.datetime.fromtimestamp(self.clock(), tz).hour
        return in_quiet_hours(hour, self.settings.quiet_hours)

    def alert(self, job, r):
        if r.get('error') and not r.get('alerted') and not self.quiet():
            # At-most-once output: persist before stdout (a crash can lose an alert, never duplicate it).
            r['alerted'] = True
            self.save(job, r)
            print('Git queue: ' + job[:12] + ' ' + r['status'] + ' (' + r['error'] + ')')

    def consume(self, job, r):
        c, registry_hash = self.config(r['project'])
        self.validate(job, r, c, registry_hash)
        self.private(c)
        head = self.remote(c)
        if r['candidate'] and head == r['candidate']:
            r['status'] = 'delivered'
            self.save(job, r)
            return
        if head != r['base']:
            raise Stop('divergence')
        if not r['candidate']:
            r['candidate'] = self.prepare(job, r, c)
            r['status'] = 'prepared' if r['candidate'] else 'nochange'
            self.save(job, r)
        if r['candidate']:
            if r['attempts'] >= self.settings.max_attempts:
                raise Stop('retry-limit')
            r['attempts'] += 1
            r['status'] = 'verifying'
            self.save(job, r)  # Candidate is durable BEFORE any possibly successful push.
            try:
                self.push(job, r, c)
            except Network:
                # Ambiguous: the push may have landed. Look before deciding anything.
                head = self.remote(c)
                if head == r['candidate']:
                    r['status'] = 'delivered'
                    self.save(job, r)
                    return
                if head != r['base']:
                    raise Stop('divergence')
                raise
            if self.remote(c) != r['candidate']:
                raise Stop('verification')
            r['status'] = 'delivered'
            self.save(job, r)

    def work(self):
        """Process at most one due job. Returns its id or None."""
        s = self.settings
        with self.lock():
            items = self.status()
            corrupt = [item for item in items if item['status'] == 'corrupt']
            # Order per remote must hold even when a record is untrusted. A corrupt record holds every job on the
            # remote of its provable owner (verified_owner); if the owner is not provable, it holds every job.
            held = {self.remote_of(item['project']) for item in corrupt}
            hold_all = None in held
            items = [item for item in items if item['status'] != 'corrupt']
            for item in items:
                self.alert(item['job'], self.record(item['job']))
            processed = None
            for item in items:
                job = item['job']
                if corrupt and (hold_all or self.remote_of(item['project']) in held | {None}):
                    continue
                r = self.record(job)
                if r['status'] not in PENDING or r['due'] > self.clock():
                    continue
                try:
                    self.consume(job, r)
                except Network:
                    failures = r.get('failures', 0) + 1
                    new_status = 'blocked' if failures >= s.max_attempts else (
                        'verifying' if r['candidate'] else 'retry')
                    changed = (r.get('error'), r['status']) != ('network', new_status)
                    r.update(status=new_status, error='network', failures=failures,
                             due=self.clock() + min(s.backoff_base * 2 ** (failures - 1), s.backoff_cap))
                    if changed:
                        r['alerted'] = False
                    self.save(job, r)
                    self.alert(job, r)
                except Exception as error:
                    r.update(status='blocked', error=error.code if isinstance(error, Stop) else 'validation',
                             alerted=False)
                    self.save(job, r)
                    self.alert(job, r)
                processed = job
                break
            if corrupt:
                raise Stop('record-corrupt ' + corrupt[0]['job'][:12])
            return processed

    # ---- intake ---------------------------------------------------------

    def check_message(self, message):
        if (not isinstance(message, str) or not message.strip() or len(message) > 160
                or any(ord(ch) < 32 for ch in message)):
            raise Stop('message')
        with tempfile.TemporaryDirectory(prefix='queue-message-') as tmp:
            root = Path(tmp)
            (root / 'message.txt').write_text(message)
            self.scan(root, ['message.txt'], {})

    def collect(self, project, c):
        if self.collector:
            return self.collector(project, c)
        if c['adapter'] == 'remote':
            argv = c.get('collector')
            if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
                raise Stop('collector')
            script = collector_script(c['root'], c['files'])
            try:
                raw = safeio.run(argv, input=script.encode())
                return safeio.decode_snapshot(raw, c['files'])
            except SafeError:
                raise Stop('collector') from None
        return {n: read(c['root'], n) for n in c['files']}

    def complete(self, project, message):
        with self.lock():
            self.check_message(message)
            registry_raw = self.registry.read_bytes()
            c, registry_hash = self.config(project, registry_raw)
            self.private(c)
            for args in [('remote', 'get-url', '--all', 'origin'), ('remote', 'get-url', '--push', '--all', 'origin')]:
                if self.git(c['repo'], *args).decode().splitlines() != [c['remote']]:
                    raise Stop('remote')
            tracked = self.git(c['repo'], 'ls-files', '-z').decode().rstrip('\0').split('\0')
            if set(tracked) - self.allowed(c):
                raise Stop('tracked-path')
            unknown = self.git(c['repo'], 'ls-files', '--others', '--exclude-standard', '-z').decode().rstrip('\0')
            if unknown and set(unknown.split('\0')) - set(c.get('additions', [])):
                raise Stop('new-path')
            if set(c['files']) - set(tracked) - set(c.get('additions', [])):
                raise Stop('new-path')
            base = self.remote(c)
            source_head = None
            if c['adapter'] == 'local':
                source_head = self.git(c['repo'], 'rev-parse', 'HEAD').decode().strip()
                if source_head != base:
                    # The queue never moves the source HEAD, so after a delivery the remote is
                    # ahead. Accept only if exactly one verified delivery explains that gap.
                    matches = []
                    for item in self.status():
                        if item['status'] == 'corrupt' and item['project'] in (project, None):
                            raise Stop(item['error'])  # Delivery evidence for this project is unprovable.
                        if item['project'] == project and item['status'] == 'delivered' and item['sha'] == base:
                            previous = self.record(item['job'])
                            self.validate(item['job'], previous, *self.historical_config(item['job'], previous, c))
                            if previous['source_head'] != source_head:
                                raise Stop('source-head')
                            matches.append(item['job'])
                    if len(matches) != 1:
                        raise Stop('source-head')
            source = self.collect(project, c)
            if set(source) != set(c['files']):
                raise Stop('manifest')
            if sum(map(len, source.values())) > MAX_TOTAL or any(len(b) > MAX_FILE for b in source.values()):
                raise Stop('size')
            frozen = {'project': project, 'registry_hash': registry_hash, 'base': base, 'source_head': source_head,
                      'hashes': {n: digest(b) for n, b in source.items()}, 'message': message}
            job = digest(encoded(frozen))
            if (self.state / job).exists():
                return job
            # Scan in a throwaway dir first: unscanned bytes never reach durable state.
            with tempfile.TemporaryDirectory(prefix='queue-review-') as review:
                review_root = Path(review)
                for n, b in source.items():
                    dest = review_root / n
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(b)
                self.scan(review_root, list(source), c)
            with tempfile.TemporaryDirectory(prefix='.prepare-', dir=self.state) as tmp:
                root = Path(tmp)
                provenance = root / 'registry.json'
                with provenance.open('wb') as stream:
                    stream.write(registry_raw)
                    stream.flush()
                    os.fsync(stream.fileno())
                provenance.chmod(0o600)
                snapshot = root / 'snapshot'
                snapshot.mkdir()
                for n, b in source.items():
                    dest = snapshot / n
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    with dest.open('wb') as stream:
                        stream.write(b)
                        stream.flush()
                        os.fsync(stream.fileno())
                    dest.chmod(0o600)
                for directory, _, _ in os.walk(snapshot, topdown=False):
                    fsync_dir(directory)
                r = dict(frozen, status='queued', attempts=0, due=0, candidate=None, created=int(self.clock()))
                atomic(root / 'record.json', dict(r, record_hash=digest(encoded(r))))
                os.rename(root, self.state / job)
                fsync_dir(self.state)
                self.receipt(job, r)
            return job

    def fault(self, code=None, clear=False):
        """Process-level fault marker, deduplicated per transition and deferred in quiet hours."""
        with self.lock():
            path = self.state / 'fault.json'
            if clear:
                if path.exists():
                    atomic(path, {})
                return
            old = json.loads(read(self.state, 'fault.json')) if path.exists() else {}
            if code is not None and old.get('code') != code:
                old = {'code': code, 'alerted': False}
                atomic(path, old)
            if old.get('code') and not old.get('alerted') and not self.quiet():
                old['alerted'] = True
                atomic(path, old)
                print('Git queue: stopped (' + old['code'] + ')')


def main(argv=None, factory=None):
    parser = argparse.ArgumentParser(prog='verified-upload-queue', description=__doc__.split('\n')[0])
    parser.add_argument('--registry', help='registry JSON (default: $VUQ_REGISTRY or XDG config)')
    parser.add_argument('--state', help='queue state dir (default: $VUQ_STATE_DIR or XDG state)')
    sub = parser.add_subparsers(dest='action', required=True)
    complete = sub.add_parser('complete', help='freeze and enqueue a verified snapshot (no push)')
    complete.add_argument('project')
    complete.add_argument('--message', required=True)
    sub.add_parser('work', help='process at most one due job (model-free)')
    sub.add_parser('status', help='print project/job/status/sha as JSON')
    args = parser.parse_args(argv)
    if factory is None:
        def factory():
            return Queue(registry=args.registry, state=Path(args.state).absolute() if args.state else None)
    engine = None
    try:
        engine = factory()
        if args.action == 'complete':
            engine.complete(args.project, args.message)
            engine.fault(clear=True)
        elif args.action == 'work':
            engine.work()
            engine.fault()
        else:
            with engine.lock():
                print(json.dumps(engine.status(), ensure_ascii=False))
        return 0
    except Exception as error:
        if isinstance(error, Stop) and error.code == 'busy':
            return 0 if args.action == 'work' else 1
        if engine is not None:
            try:
                engine.fault(error.code if isinstance(error, Stop) else 'validation')
            except Exception:
                pass  # Cannot safely persist dedupe state: nonzero exit, no repeated text.
        return 1


__all__ = ['Queue', 'Stop', 'Network', 'main', 'digest', 'encoded', 'collector_script']
