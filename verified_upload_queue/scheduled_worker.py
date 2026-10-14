"""Script-only scheduler entry point (cron/systemd timer). Never calls a model.

Runs `work` with a minimal, predictable environment so the scheduler's own
environment (NODE_OPTIONS, inherited GIT_* variables, odd PATH) cannot change
behaviour. Everything configurable is still read from VUQ_* variables.
"""
import os
import sys

SAFE_PATH = '/usr/local/bin:/usr/bin:/bin'
PASSTHROUGH_PREFIXES = ('VUQ_', 'XDG_')
PASSTHROUGH = ('HOME', 'TMPDIR', 'LANG', 'LC_ALL', 'TZ')


def build_env(environ):
    env = {k: v for k, v in environ.items() if k in PASSTHROUGH or k.startswith(PASSTHROUGH_PREFIXES)}
    extra = environ.get('VUQ_EXTRA_PATH', '')
    env['PATH'] = ':'.join(p for p in (extra, SAFE_PATH) if p)
    return env


def main(environ=None, execve=os.execve, python=None):
    environ = dict(os.environ if environ is None else environ)
    python = python or sys.executable
    execve(python, [python, '-m', 'verified_upload_queue', 'work'], build_env(environ))


if __name__ == '__main__':
    main()
