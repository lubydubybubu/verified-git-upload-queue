# verified-git-upload-queue

[English](README.md)

**완료된** 작업만 Git에 올리는 의존성 없는 작은 Python 도구입니다.
사람(또는 자신의 작업을 검증한 AI 에이전트)이 프로젝트를 명시적으로 *complete* 처리하면,
큐는 그 순간의 허용 목록 파일을 secret 검사 후 스냅샷으로 동결합니다. 이후 모델을 호출하지 않는
예약 worker가 예상한 원격 base 위에 정확히 하나의 commit을 만들어 push하고, 원격이 실제로 그
commit을 가리키는지 **확인**합니다.

> **역할 명시.** 문제 정의, 안전 요구사항, 작업 상태 머신, 실패 정책 등 시스템 설계는 제가 했고
> 실제 제 자동화 환경에서 사용했습니다. 코드는 제 지시에 따라 AI 코딩 에이전트(Claude)가 구현했으며,
> 검증했습니다. 비공개 원본은 실제 운영 중이고, 이 일반화된 공개 버전은 오프라인 테스트와 로컬 데모로 검증했습니다. 직접 손으로 작성했다고 주장하지 않습니다.

## 해결하려는 문제

AI 에이전트나 스크립트가 프로젝트를 수정할 때 "소스를 Git에 백업"은 생각보다 어렵습니다.

- **언제 끝난 것인가?** 저장 시점이나 타이머로 자동 commit하면 미완성·깨진·secret 포함 상태가 올라갑니다.
- **정확히 무엇을 올리는가?** push 시점에 파일을 읽으면 검증 *이후* 편집이 조용히 섞입니다.
- **정말 반영되었나?** `git push` 성공(또는 timeout)은 원격 상태의 증거가 아닙니다.
- **실패하면?** 모호한 네트워크 오류 후 무작정 재시도하면 중복 commit이 생기고, rebase/force push로
  분기를 "해결"하면 다른 사람의 작업을 지웁니다.
- **무엇이 새는가?** `.env`, 설정 속 토큰, 로그, 런타임 데이터는 절대 들어가면 안 됩니다.

## 아키텍처

```mermaid
flowchart LR
    subgraph Intake["complete (명시적, 잠금 보유)"]
        A[에이전트/사람<br/>작업 검증 완료] -->|complete PROJECT --message| B[Registry 검사<br/>허용 목록, remote, owner]
        B --> C[소스 검사<br/>tracked/untracked 경로,<br/>source HEAD vs remote]
        C --> D[허용 파일 수집<br/>symlink 금지, 크기 제한]
        D --> E[임시 디렉터리에서 검사<br/>휴리스틱 + 구문 + gitleaks]
        E --> F[(영구 작업<br/>snapshot/ + record.json<br/>+ registry 원문)]
    end
    subgraph Worker["work (스케줄러, 모델 호출 없음)"]
        F --> G[작업 재검증<br/>ID, 해시, 재검사]
        G --> H[ls-remote main == base?]
        H -->|예| I[스냅샷으로 전용<br/>bare repo에서 commit 생성]
        I --> J[candidate SHA 기록]
        J --> K[git push candidate:main]
        K --> L[ls-remote main == candidate?]
        L -->|예| M[delivered + receipt]
    end
    H -->|아니오| X[blocked: divergence]
    L -->|아니오| Y[blocked: verification]
    S[(원본 저장소)] -. 읽기 전용, 변경 없음 .-> D
    R[(원격: GitHub / bare repo)] <--> H & K & L
```

## 작업 상태 머신

```mermaid
stateDiagram-v2
    [*] --> queued: complete (스냅샷 동결 + 검사)
    queued --> nochange: base와 tree 동일
    queued --> prepared: candidate commit 생성
    prepared --> verifying: candidate 기록, attempt++, push
    verifying --> delivered: remote main == candidate
    verifying --> verifying: 네트워크 오류, 원격 확인 불가 (backoff, push 전 재확인)
    queued --> retry: candidate 전 네트워크 오류
    retry --> prepared: 예정 시각, candidate 생성
    retry --> nochange: 예정 시각, 변경 없음
    verifying --> blocked: 네트워크 실패 3회 / 분기 / 검증 실패
    queued --> blocked: 무결성, 검사, registry, 인증, 분기
    retry --> blocked: 실패 3회
    nochange --> [*]
    delivered --> [*]
    blocked --> [*]: 사람이 원인 확인 후 명시적으로 재접수
```

| 상태 | 의미 |
|---|---|
| `queued` | 동결·검사된 스냅샷 접수. 아직 push 없음. |
| `prepared` | 작업 전용 객체 저장소에 candidate commit 생성. |
| `verifying` | candidate SHA를 영구 기록함. push가 반영됐을 수도, 아닐 수도 있음. |
| `retry` | candidate 이전의 일시적 네트워크 오류. backoff 후 재시도. |
| `delivered` | 원격 `main`이 candidate SHA임을 독립적으로 확인. |
| `nochange` | 스냅샷이 원격 base와 같음. commit 없음. |
| `blocked` | 종료 상태. secret 없는 짧은 코드 (`divergence`, `secret`, `auth`, `integrity` 등). |

## 설계 결정

**왜 명시적 완료인가?** "완료"는 판단이지 파일 시스템이 관찰할 수 있는 사건이 아닙니다. 저장, 타이머,
테스트 파일 존재는 완료 신호가 아닙니다. `complete` 호출을 요구하면 판단의 책임이 작업을 검증한 쪽에
남고, 모든 업로드에 명확한 주체와 메시지가 생깁니다. 완료 신호가 없으면 업로드도 없습니다(테스트 있음).

**왜 스냅샷을 동결하는가?** worker는 몇 분~몇 시간 뒤에 실행될 수 있습니다. push 시점에 작업 트리를
읽으면 검증 이후의 편집이 "검증됨" 메시지로 올라갑니다. 그래서 `complete`가 허용 파일의 바이트를 작업에
복사하고 파일별 SHA-256을 기록하며, `{project, registry 해시, 예상 base, source HEAD, 파일 해시, message}`로
작업 ID를 만듭니다. 이후 스냅샷·기록·registry가 바뀌면 해시가 달라져 작업이 중단됩니다. 검사되지 않은
바이트는 영구 저장소에 들어가지 않습니다(임시 디렉터리에서 먼저 검사).

**왜 원격 SHA를 확인하는가?** push의 종료 코드는 클라이언트의 주장일 뿐이고, 중요한 사실은 원격
`refs/heads/main`이 가리키는 값입니다. push 후 독립적인 `ls-remote`로 candidate와 같을 때만 `delivered`로
표시합니다. candidate도 매 실행마다 부모·메시지·tree·파일 해시·재검사로 다시 검증하므로, 손상된
`candidate` 필드로 전달을 꾸며낼 수 없습니다.

**왜 모호한 push를 무작정 재시도하지 않는가?** push 중 timeout이나 연결 끊김은 ref 갱신 여부를 알려주지
않습니다. 다시 push하면 다른 작업자와 경합할 수 있고, commit을 다시 만들면 중복이 생깁니다. 그래서 push
*전에* candidate SHA를 기록하고, 네트워크 오류 후에는 먼저 원격을 확인합니다. candidate와 같으면 delivered,
여전히 base면 backoff 후 재시도 가능, 그 외는 `blocked: divergence`. 원격 조회도 불가능하면 `verifying`에
머물고 다음 실행에서 push 전에 다시 확인합니다. commit 시각을 작업 생성 시각으로 고정해, commit과 기록
사이에 프로세스가 죽어도 바이트 단위로 동일한 commit이 재생성됩니다.

그 밖의 의도적 선택:

- **원본 저장소를 변경하지 않음.** plumbing 명령(`hash-object`, `update-index`, `commit-tree`)으로 작업별
  bare repo에서 commit을 만듭니다. 후속 완료는 변하지 않은 source HEAD와 원격 사이를 정확히 하나의 검증된
  delivered 작업이 설명할 때만 허용합니다.
- **pull/rebase/merge/force push 없음.** 분기는 사람이 판단합니다.
- **denylist가 아닌 allowlist.** 등록된 경로만 읽고, `.git*`, `.env*`, `*key*`, `*token*`, `*secret*`,
  `*.pem`, `*.log`, `state/`, `data/`, `uploads/`, `logs/`는 등록되어도 거부합니다. 새 파일은 `additions`
  등록이 필요하고 삭제는 자동화하지 않습니다.
- **검사기 2개, 예외 방식 1개.** 줄 단위 secret 휴리스틱은 검토된 정확한 한 줄의 SHA-256
  (`reviewed_hashes`)로만 예외 처리됩니다. gitleaks는 예외 없이 원본 전체를 검사합니다.
- **일시적일 가능성이 있는 오류만 재시도.** 네트워크 오류 최대 3회, 지수 backoff(300초 → 600초, 최대
  1200초). 인증·검사·무결성·registry 변경·미확인 오류는 blocked.
- **조용하고 가려진 출력.** 정상 실행은 출력이 없습니다. 오류는 상태 전이당 짧은 코드 한 줄(출력 전에
  기록: 최대 1회)이며, 설정한 조용한 시간에는 보류됩니다.
- **단일 작성자.** 상태 디렉터리 `flock`으로 `complete`와 `work`를 직렬화합니다.

## 사용법

필요: Linux/POSIX, Python 3.11 이상, Git, `PATH`의 [gitleaks](https://github.com/gitleaks/gitleaks)
(또는 `VUQ_GITLEAKS`), private 저장소 확인과 credential helper용 GitHub CLI(`gh`). JavaScript 파일을
등록할 때만 `node`가 필요합니다(`node --check`).

```sh
pip install .
mkdir -p ~/.config/verified-git-upload-queue
cp examples/queue_registry.example.json ~/.config/verified-git-upload-queue/registry.json
# 절대 경로, GitHub owner/repo, 명시적 파일 목록으로 수정

export VUQ_GITHUB_OWNERS=example-org
export VUQ_TIMEZONE=Asia/Seoul VUQ_QUIET_HOURS=23-8

verified-upload-queue complete example-api --message "Add health endpoint (tests pass)"
verified-upload-queue work      # 보통 cron/systemd가 몇 분마다 실행
verified-upload-queue status    # JSON: project / job / status / sha
```

```cron
*/5 * * * * VUQ_GITHUB_OWNERS=example-org /usr/bin/python3 -m verified_upload_queue.scheduled_worker
```

환경 변수 설명은 [영문 README의 Configuration 표](README.md#usage)를 참고하세요. 주요 항목:
`VUQ_REGISTRY`, `VUQ_STATE_DIR`(XDG 기본값), `VUQ_GITHUB_OWNERS`(비어 있으면 모든 GitHub remote 거부),
`VUQ_REQUIRE_PRIVATE`, `VUQ_GITLEAKS`/`VUQ_GH`/`VUQ_NODE`, `VUQ_TIMEZONE`/`VUQ_QUIET_HOURS`,
`VUQ_COMMIT_NAME`/`VUQ_COMMIT_EMAIL`, `VUQ_EXTRA_PATH`.

## 테스트와 데모

```sh
python -m venv .venv && .venv/bin/pip install -e ".[test]"
.venv/bin/python -m pytest -q          # 또는: python3 -m unittest discover -s tests -t .
sh examples/demo.sh                    # 임시 로컬 bare repo 대상 end-to-end
docker compose run --rm test
docker compose run --rm demo
```

모든 테스트는 오프라인입니다. 임시 bare 저장소에 실제 Git을 쓰고, scanner는 `/bin/true`/`/bin/false`
대역, private 확인은 주입합니다. 중복 제거, 스냅샷 동결, push 전/후 충돌, 모호한 timeout, 재시도 상한,
분기, 기록·스냅샷·registry 변조, symlink/traversal, 알림 보류를 다룹니다. CI는 Python 3.11/3.12와
gitleaks 검사를 실행합니다.

## 한계

- Linux/POSIX 전용 (`fcntl.flock`, `O_NOFOLLOW`, `dir_fd`).
- `main` 단일 브랜치. 명시적 등록 없이는 삭제·이름 변경·새 파일 없음.
- secret 휴리스틱은 완전한 탐지기가 아니며 gitleaks 뒤의 보조 수단입니다.
- `remote` adapter 스냅샷은 원본 호스트에서 파일 간 원자적이지 않습니다. 편집이 끝난 뒤 완료하세요.
- `flock`은 이 도구의 인스턴스끼리만 조율합니다.
- 알림은 최대 1회: 기록과 출력 사이에 죽으면 그 알림은 유실됩니다. `status`와 `receipt.json`이 근거입니다.
- `record.json`을 읽을 수 없거나 checksum이 맞지 않는 작업은 `status`에 `corrupt`로 표시됩니다. `work`는 그 작업과, 소유 프로젝트가 증명되면(불변 필드 해시가 작업 ID와 같고 registry_hash가 현재 registry와 같을 때) 그 원격으로 올라가는 작업을 모두 보류하고, 증명되지 않으면 모든 작업을 보류한 채 나머지 원격의 작업만 처리한 뒤 `record-corrupt <작업 ID 앞부분>` fault로 nonzero exit합니다. 손상된 기록은 자동으로 고치거나 지우지 않습니다.
- 오래된 작업·스냅샷·객체는 자동 정리하지 않습니다.
- GitHub 전용 검사(`gh api`, owner 허용 목록). 다른 forge는 adapter가 필요합니다.

## 라이선스

MIT © lUbY
