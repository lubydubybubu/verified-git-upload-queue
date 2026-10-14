"""Runtime settings from environment variables, with XDG defaults. No hardcoded hosts or users."""
from dataclasses import dataclass, field
import os
from pathlib import Path
import re
import shutil


def _xdg(var, fallback):
    value = os.environ.get(var)
    if value and Path(value).is_absolute():
        return Path(value)
    return Path.home() / fallback


def _which(env_var, name):
    explicit = os.environ.get(env_var)
    if explicit:
        return explicit
    return shutil.which(name) or name


def parse_quiet_hours(text):
    """'23-8' -> (23, 8). Empty/None -> None (no quiet hours)."""
    if not text:
        return None
    match = re.fullmatch(r'\s*(\d{1,2})\s*-\s*(\d{1,2})\s*', text)
    if not match:
        raise ValueError('quiet hours must look like START-END, e.g. 23-8')
    start, end = int(match.group(1)), int(match.group(2))
    if not (0 <= start < 24 and 0 <= end < 24) or start == end:
        raise ValueError('quiet hours out of range')
    return start, end


def in_quiet_hours(hour, quiet):
    if quiet is None:
        return False
    start, end = quiet
    return start <= hour < end if start < end else (hour >= start or hour < end)


@dataclass
class Settings:
    state_dir: Path = field(default_factory=lambda: Path(
        os.environ.get('VUQ_STATE_DIR') or _xdg('XDG_STATE_HOME', '.local/state') / 'verified-git-upload-queue'))
    registry: Path = field(default_factory=lambda: Path(
        os.environ.get('VUQ_REGISTRY') or _xdg('XDG_CONFIG_HOME', '.config') / 'verified-git-upload-queue' / 'registry.json'))
    scanner: str = field(default_factory=lambda: _which('VUQ_GITLEAKS', 'gitleaks'))
    gh: str = field(default_factory=lambda: _which('VUQ_GH', 'gh'))
    node: str = field(default_factory=lambda: _which('VUQ_NODE', 'node'))
    # Comma-separated GitHub owners/orgs allowed as push targets. Empty = refuse all GitHub remotes.
    github_owners: tuple = field(default_factory=lambda: tuple(
        o.strip() for o in os.environ.get('VUQ_GITHUB_OWNERS', '').split(',') if o.strip()))
    require_private: bool = field(default_factory=lambda: os.environ.get('VUQ_REQUIRE_PRIVATE', '1') != '0')
    timezone: str = field(default_factory=lambda: os.environ.get('VUQ_TIMEZONE', 'UTC'))
    quiet_hours: tuple = field(default_factory=lambda: parse_quiet_hours(os.environ.get('VUQ_QUIET_HOURS', '')))
    commit_name: str = field(default_factory=lambda: os.environ.get('VUQ_COMMIT_NAME', 'Verified Upload Queue'))
    commit_email: str = field(default_factory=lambda: os.environ.get('VUQ_COMMIT_EMAIL', 'upload-queue@localhost'))
    max_attempts: int = 3
    backoff_base: int = 300
    backoff_cap: int = 1200
