# verified-git-upload-queue

[한국어](README.ko.md)

A small, dependency-free Python tool that uploads **finished** work to Git — and only finished work.
A human (or an AI agent that has verified its own work) explicitly marks a project *complete*;
the queue freezes an allowlisted, secret-scanned snapshot of that moment, and a model-free
scheduled worker later turns it into exactly one commit on top of the expected remote base,
pushes it, and **proves** the remote now points at that commit.

> **Role statement.** I designed this system — the problem framing, the safety requirements, the
> job state machine and the failure policy — and used it in my own automation setup. The code
> was implemented with AI coding agents (Claude) under my direction and then independently
> verified: the private original runs in production; this generalized public version is verified by its
> offline test suite and the local demo. I am not claiming to have hand-written it.

## The problem

When AI agents (or scripts) edit projects, "back the source up to Git" sounds trivial and is not:

- **When is work done?** Auto-committing on file save or on a timer uploads half-finished,
  broken or secret-bearing states.
- **What exactly is being uploaded?** If the worker reads files at push time, edits made *after*
  the work was verified ship silently.
- **Did it actually land?** `git push` exiting 0 (or timing out) is not proof of the remote state.
- **What happens on failure?** Blind retries after an ambiguous network error can create
  duplicate commits; "fixing" divergence with rebase/force push destroys someone else's work.
- **What leaks?** `.env` files, tokens in config, logs and runtime data must never get in.

## Architecture

```mermaid
flowchart LR
    subgraph Intake["complete (explicit, holds lock)"]
        A[Agent / human<br/>verified the work] -->|complete PROJECT --message| B[Registry check<br/>allowlist, remote, owner]
        B --> C[Source checks<br/>tracked/untracked paths,<br/>source HEAD vs remote]
        C --> D[Collect allowlisted files<br/>no symlinks, size caps]
        D --> E[Scan in temp dir<br/>heuristic + syntax + gitleaks]
        E --> F[(Durable job<br/>snapshot/ + record.json<br/>+ registry provenance)]
    end
    subgraph Worker["work (scheduler, model-free)"]
        F --> G[Re-validate job<br/>ID, hashes, re-scan]
        G --> H[ls-remote main == base?]
        H -->|yes| I[Build commit in private<br/>bare repo from snapshot]
        I --> J[Persist candidate SHA]
        J --> K[git push candidate:main]
        K --> L[ls-remote main == candidate?]
        L -->|yes| M[delivered + receipt]
    end
    H -->|no| X[blocked: divergence]
    L -->|no| Y[blocked: verification]
    S[(Source repo)] -. read only, never mutated .-> D
    R[(Remote: GitHub / bare repo)] <--> H & K & L
```

Components:

- `verified_upload_queue/engine.py` — the queue (`complete`, `work`, `status`).
- `verified_upload_queue/safeio.py` — path validation, `O_NOFOLLOW` descriptor reads, quiet subprocess runner.
- `verified_upload_queue/settings.py` — all configuration from `VUQ_*` env vars / XDG defaults.
- `verified_upload_queue/scheduled_worker.py` — cron/systemd entry point with a scrubbed environment.

## Job state machine

```mermaid
stateDiagram-v2
    [*] --> queued: complete (snapshot frozen + scanned)
    queued --> nochange: tree identical to base
    queued --> prepared: candidate commit built
    prepared --> verifying: candidate persisted, attempt++ , push
    verifying --> delivered: remote main == candidate
    verifying --> verifying: network error, remote unreachable (backoff, re-check first)
    queued --> retry: network error before candidate
    retry --> prepared: due, candidate built
    retry --> nochange: due, no diff
    verifying --> blocked: network failures >= 3 / divergence / verification
    queued --> blocked: integrity, scan, registry, auth, divergence
    retry --> blocked: failures >= 3
    nochange --> [*]
    delivered --> [*]
    blocked --> [*]: human investigates, re-submits explicitly
```

| Status | Meaning |
|---|---|
| `queued` | Frozen, scanned snapshot accepted; nothing pushed. |
| `prepared` | Candidate commit built in the job's private object store. |
| `verifying` | Candidate SHA durably recorded; a push may or may not have landed. |
| `retry` | Transient network error before a candidate existed; due after backoff. |
| `delivered` | Remote `main` was independently observed at the candidate SHA. |
| `nochange` | Snapshot equals the remote base; no commit created. |
| `blocked` | Terminal. Short secret-free error code (`divergence`, `secret`, `auth`, `integrity`, …). |

## Design decisions

**Why explicit completion?** "Done" is a judgement, not an event the file system can observe.
A save, a timer or a passing test file are not completion signals. Requiring an explicit
`complete` call puts that judgement where it belongs — with whoever verified the work — and gives
every upload a clear owner and message. No completion, no upload (there is a test for that).

**Why a frozen snapshot?** The worker might run minutes or hours later. If it read the working
tree at push time, whatever was edited after verification would ship under a "verified" message.
Instead, `complete` copies the allowlisted bytes into the job, records a SHA-256 per file, and
derives the job ID from `{project, registry hash, expected base, source HEAD, file hashes, message}`.
Any later tampering with the snapshot, record or registry changes a hash and blocks the job.
Unscanned bytes never reach durable state: scanning happens in a temp dir first.

**Why verify the remote SHA?** A successful `git push` exit code is a claim by the client; the only
fact that matters is what `refs/heads/main` on the remote points at. After every push the worker
runs an independent `ls-remote` and only marks `delivered` when it equals the candidate it built.
The candidate itself is re-derived on every run (parent, message, tree, per-file hashes, re-scan),
so a corrupted `candidate` field cannot invent a delivery.

**Why never blindly retry an ambiguous push?** A timeout or "connection reset" during push does not
tell you whether the ref was updated. Pushing again could race a collaborator, and rebuilding the
commit would create a duplicate. So the candidate SHA is persisted *before* the push; after a
network error the worker first looks at the remote: equal to candidate → delivered; still at base →
safe to retry later with backoff; anything else → `blocked: divergence`. If the remote can't even be
read, the job stays in `verifying` and the next run re-checks before considering another push. Commit
timestamps are fixed to the job's creation time, so a crash between commit and persistence
reproduces the byte-identical commit instead of a new one.

Other deliberate choices:

- **Never mutate the source repo.** Commits are built with plumbing (`hash-object`, `update-index`,
  `commit-tree`) in a per-job bare repo. The source HEAD/index/working tree are untouched; follow-up
  completions are accepted only when exactly one verified delivery explains the gap between the
  unchanged source HEAD and the remote.
- **No pull, rebase, merge or force push.** Divergence is a human decision.
- **Allowlist, not denylist.** Only registered paths are read; `.git*`, `.env*`, `*key*`, `*token*`,
  `*secret*`, `*.pem`, `*.log`, `state/`, `data/`, `uploads/`, `logs/` are refused even if listed.
  New files require an explicit `additions` entry; deletions are never automated.
- **Two scanners, one exemption mechanism.** A line-based secret heuristic can be bypassed only by
  the SHA-256 of an exact reviewed line (`reviewed_hashes`). gitleaks always scans the original
  bytes with no exemptions.
- **Retry only what is plausibly transient.** Network errors: max 3, exponential backoff
  (300 s → 600 s, capped at 1200 s). Auth, scan, integrity, registry changes, unknown errors: blocked.
- **Quiet, redacted output.** Normal runs print nothing. Errors print one short code per state
  transition (persisted before printing: at-most-once) and are deferred during configurable quiet hours.
- **Single writer.** `flock` on the state directory serialises `complete` and `work`.

## Usage

Requirements: Linux/POSIX, Python ≥ 3.11, Git, [gitleaks](https://github.com/gitleaks/gitleaks) on
`PATH` (or `VUQ_GITLEAKS`), and the GitHub CLI (`gh`) for the private-repo check and credential helper.
`node` is only needed if you register JavaScript files (syntax check via `node --check`).

```sh
pip install .
mkdir -p ~/.config/verified-git-upload-queue
cp examples/queue_registry.example.json ~/.config/verified-git-upload-queue/registry.json
# edit it: absolute paths, your GitHub owner/repo, explicit file list

export VUQ_GITHUB_OWNERS=example-org          # comma-separated owners allowed as push targets
export VUQ_TIMEZONE=Asia/Seoul VUQ_QUIET_HOURS=23-8

verified-upload-queue complete example-api --message "Add health endpoint (tests pass)"
verified-upload-queue work      # normally run by cron/systemd every few minutes
verified-upload-queue status    # JSON: project / job / status / sha
```

Scheduler example (cron, every 5 minutes):

```cron
*/5 * * * * VUQ_GITHUB_OWNERS=example-org /usr/bin/python3 -m verified_upload_queue.scheduled_worker
```

Configuration (`VUQ_*` environment variables):

| Variable | Default | Purpose |
|---|---|---|
| `VUQ_REGISTRY` | `$XDG_CONFIG_HOME/verified-git-upload-queue/registry.json` | Project registry |
| `VUQ_STATE_DIR` | `$XDG_STATE_HOME/verified-git-upload-queue` | Durable jobs (mode 0700) |
| `VUQ_GITHUB_OWNERS` | *(empty → all GitHub remotes refused)* | Allowed `owner` in `owner/repo` |
| `VUQ_REQUIRE_PRIVATE` | `1` | Refuse non-private GitHub repos (checked via `gh api`) |
| `VUQ_GITLEAKS`, `VUQ_GH`, `VUQ_NODE` | from `PATH` | Tool locations |
| `VUQ_TIMEZONE`, `VUQ_QUIET_HOURS` | `UTC`, none | Alert deferral window, e.g. `23-8` |
| `VUQ_COMMIT_NAME`, `VUQ_COMMIT_EMAIL` | `Verified Upload Queue`, `upload-queue@localhost` | Commit identity |
| `VUQ_EXTRA_PATH` | — | Prepended to the scheduled worker's minimal `PATH` |

Registry fields per project: `adapter` (`local` = the Git repo is the source; `remote` = files are
pulled read-only by a `collector` command such as `ssh host python3 -`, and the repo's `README.md` /
`.gitignore` are preserved from the remote base), `repo`, `root`, `github`, `remote`, `files`,
`additions`, `reviewed_hashes`. See [`examples/queue_registry.example.json`](examples/queue_registry.example.json).

## Tests and demo

```sh
python -m venv .venv && .venv/bin/pip install -e ".[test]"
.venv/bin/python -m pytest -q          # or: python3 -m unittest discover -s tests -t .
sh examples/demo.sh                    # end-to-end against a throwaway local bare repo
docker compose run --rm test           # same, containerised
docker compose run --rm demo
```

All tests are offline: real Git against temporary bare repositories, a scanner stub (`/bin/true` /
`/bin/false`), and an injected private-repo check. They cover dedupe, frozen snapshots, crash before
/ after push, ambiguous timeouts, retry caps, divergence, tampered records/snapshots/registries,
symlinks and traversal, and alert deferral. CI runs them on Python 3.11 and 3.12 plus a gitleaks scan.

## Limitations

- Linux/POSIX only (`fcntl.flock`, `O_NOFOLLOW`, `dir_fd`).
- Targets a single branch, `main`. No deletions, renames or new files without explicit registration.
- The secret heuristic is not a complete detector; it is a second line behind gitleaks.
- Snapshots of a `remote` adapter are not atomic across files on the source host — complete after
  edits have stopped.
- `flock` coordinates instances of this tool only, not editors or other Git clients.
- At-most-once alerts: a crash between persisting and printing loses that alert; `status` and the
  per-job `receipt.json` are the source of truth.
- A job whose `record.json` is unreadable or fails its checksum is listed as `corrupt` by `status`. `work`
  holds it and every job on its owner's remote when the owner is provable (its frozen fields hash to
  the job ID and its registry_hash equals the current registry's), otherwise every job, keeps serving other remotes, and exits nonzero with a
  `record-corrupt <job prefix>` fault. Corrupt records are never repaired or deleted automatically.
- Old jobs, snapshots and object stores are not garbage-collected.
- GitHub-specific checks (`gh api`, owner allowlist) — other forges would need an adapter.

## License

MIT © lUbY
