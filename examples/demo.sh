#!/bin/sh
# End-to-end demo against a throwaway local bare repository. No network, no GitHub.
# Usage: sh examples/demo.sh   (or: docker compose run --rm demo)
set -eu

WORK=$(mktemp -d "${TMPDIR:-/tmp}/vuq-demo.XXXXXX")
trap 'rm -rf "$WORK"' EXIT
cd "$WORK"

git init -q --bare -b main remote.git
git init -q -b main source
git -C source config user.name "Demo User"
git -C source config user.email "demo@example.invalid"
printf 'print("hello")\n' > source/app.py
printf '# demo project\n' > source/README.md
git -C source add . && git -C source commit -q -m "initial"
git -C source remote add origin "$WORK/remote.git"
git -C source push -q origin main

cat > registry.json <<EOF
{"demo": {"adapter": "local", "repo": "$WORK/source", "root": "$WORK/source",
          "github": "example-org/demo", "remote": "$WORK/remote.git",
          "files": ["app.py", "README.md"], "additions": [], "reviewed_hashes": {}}}
EOF

python3 - "$WORK" <<'EOF'
import json, subprocess, sys
from pathlib import Path
from verified_upload_queue import Queue
from verified_upload_queue.settings import Settings

work = Path(sys.argv[1])
# Demo only: local bare remote, so skip GitHub owner/private checks (test_transport).
# The real gitleaks is used when available on PATH; otherwise a no-op scanner stub.
import shutil
scanner = shutil.which('gitleaks') or '/bin/true'
q = Queue(work / 'registry.json', work / 'state', scanner=scanner,
          metadata=lambda c: True, test_transport=True, settings=Settings())
head = lambda: subprocess.check_output(['git', '-C', str(work / 'remote.git'), 'rev-parse', 'main']).decode().strip()

print('scanner         :', 'gitleaks' if scanner != '/bin/true' else 'stub (/bin/true)')
print('remote main     :', head()[:12])
(work / 'source' / 'app.py').write_text('print("hello, verified world")\n')
job = q.complete('demo', 'Demo: verified change')
print('complete -> job :', job[:12], q.record(job)['status'], '(no push yet; remote', head()[:12] + ')')
(work / 'source' / 'app.py').write_text('print("edited AFTER completion - must not ship")\n')
q.work()
r = q.record(job)
print('work -> status  :', r['status'], 'candidate', r['candidate'][:12], 'remote', head()[:12])
shipped = subprocess.check_output(['git', '-C', str(work / 'remote.git'), 'show', 'main:app.py']).decode().strip()
print('shipped app.py  :', shipped)
assert r['status'] == 'delivered' and head() == r['candidate'] and 'AFTER' not in shipped
print('status          :', json.dumps(q.status()))
EOF
echo "demo: OK"
