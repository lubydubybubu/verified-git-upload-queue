"""Fail-closed path validation, descriptor-based file reads and subprocess helpers."""
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess

MAX_FILE = 4 * 1024 * 1024
MAX_TOTAL = 24 * 1024 * 1024

# Path components that must never be uploaded, regardless of the allowlist.
FORBIDDEN_COMPONENT = re.compile(
    r'(?i)(^\.git|^\.env|credential|token|secret|key|\.(pem|log)$|^(state|data|uploads|logs)($|[._-]))')


class SafeError(Exception):
    """Error whose message never contains file contents or command output."""


def validate_path(name):
    """Accept only simple, relative, non-sensitive allowlist paths."""
    if not isinstance(name, str) or not name or name.startswith('/') or '\\' in name:
        raise SafeError('Invalid allowlist path')
    parts = name.split('/')
    if any(p in ('', '.', '..') or not re.fullmatch(r'[A-Za-z0-9_.-]+', p) for p in parts):
        raise SafeError('Invalid allowlist path')
    if any(FORBIDDEN_COMPONENT.search(p) for p in parts):
        raise SafeError('Forbidden allowlist path')
    return name


def read_regular(root, name, allow_dotfile=False):
    """Read ROOT/NAME without following any symlink on the way (O_NOFOLLOW per component).

    allow_dotfile only relaxes the forbidden-name check for the single top-level
    `.gitignore` that remote-adapter repositories keep.
    """
    if not (allow_dotfile and name == '.gitignore'):
        validate_path(name)
    root = Path(root)
    if not root.is_absolute() or '..' in root.parts:
        raise SafeError('Root must be absolute without traversal')
    fd = os.open('/', os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in root.parts[1:] + tuple(name.split('/')[:-1]):
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        child = os.open(name.split('/')[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        try:
            info = os.fstat(child)
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_FILE:
                raise SafeError('Nonregular or oversized source')
            with os.fdopen(child, 'rb', closefd=False) as stream:
                data = stream.read(MAX_FILE + 1)
            if len(data) > MAX_FILE:
                raise SafeError('Oversized source')
            return data
        finally:
            os.close(child)
    except OSError:
        raise SafeError('Missing, symlink, or inaccessible path') from None
    finally:
        os.close(fd)


def run(args, cwd=None, env=None, input=None, timeout=120):
    """Run a command; never surface its output in errors (it may contain secrets)."""
    try:
        result = subprocess.run(args, cwd=cwd, env=env, input=input, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired):
        raise SafeError('Required command unavailable or timed out; output suppressed') from None
    if result.returncode:
        raise SafeError('Command failed; output suppressed')
    return result.stdout


def decode_snapshot(raw, names):
    """Decode a collector envelope: {"path": {"content": base64, "sha256": hex}, ...}."""
    try:
        if len(raw) > MAX_TOTAL * 2:
            raise ValueError()
        envelope = json.loads(raw)
        if not isinstance(envelope, dict) or set(envelope) != set(names):
            raise ValueError()
        result = {}
        for n in names:
            item = envelope[n]
            data = base64.b64decode(item['content'], validate=True)
            if len(data) > MAX_FILE or hashlib.sha256(data).hexdigest() != item['sha256']:
                raise ValueError()
            result[n] = data
        if sum(map(len, result.values())) > MAX_TOTAL:
            raise ValueError()
        return result
    except (ValueError, KeyError, TypeError):
        raise SafeError('Invalid collector snapshot; values suppressed') from None
