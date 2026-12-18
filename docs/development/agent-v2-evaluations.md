# V2 평가 실행

Decisions 단독 평가는 고정 계획의 의미 판별을, 회귀 테스트는 모델이 직접 계획을 만드는 웹·API 흐름을 검사한다.
자동개선 테스트셋은 일반 V2의 최초 계획을 API에서 독립 정답표로 채점한다.
실제 모델 평가는 각각 별도 수동 명령으로 실행한다.

[3회차 평가 기록](../verification/2026-11-11-agent-v2-round3.md)에 웹 39/40·API 37/40·Decisions 80/80과 실제 평가 조건을 기록했다.
아래 명령과 결과는 표준 V2 기준이다. 로컬 모델은 [LocalLLM 실행 가이드](agent-v2-local-llm.md)를 따른다.

| 평가 | 기본 실행량 | 범위 | 외부 준비물 |
| --- | --- | --- | --- |
| Decisions 단독 | 80회: 정상 40 / 오류 40 | 원문과 고정 계획의 의미 일치 판별 | 모델 키 |
| 회귀 테스트 | 고정 40문항을 웹·API에서 각각 실행 | 계획 → 검토 → 도구·HITL → 필요한 답변·검토·수정 → 저장 | 모델 키, 비공개 고정 문항·정답 묶음, 격리 DB·backend·frontend |
| 자동개선 테스트셋 | 학습용 100문항 또는 평가용 50문항 | 최초 계획의 대상·조건·사용자 확인·단계 연결 검사 | 모델 키, 비공개 자동개선 문항·정답, 동결 Run 묶음, 격리 DB·backend |

질문 80개는 모델 API 호출 80번이라는 뜻이 아니다. 계획·Decisions·재계획·답변 작성 등
요청 내부 호출도 비용에 포함된다. 실패 문항의 추가 유료 재실행은 자동으로 하지 않는다.

## 공통 준비

저장소 루트에서 잠금 파일에 맞는 Node/npm, Python/uv 환경을 준비한다.
전체 흐름에는 JDK 21, Docker PostgreSQL, Playwright Chromium도 필요하다.

```sh
npm ci
uv sync --project agent/python --frozen --extra tracing
uv run --project agent/python --frozen python -c 'import tiktoken; tiktoken.get_encoding("o200k_base")'
npm exec --workspace frontend -- playwright install chromium
```

키는 Git 밖의 로컬 env 파일에 둔다. 아래 비밀값 자리는 직접 설정한다.

```dotenv
OPENAI_API_KEY=<private-key>
AGENT_V2_PLAN_MODEL=gpt-6-luna
AGENT_V2_PLAN_REASONING_EFFORT=low
AGENT_V2_ANSWER_MODEL=gpt-6-luna
AGENT_V2_ANSWER_REASONING_EFFORT=low
AGENT_V2_DECISIONS_MODEL=gpt-6-luna
AGENT_V2_PLAN_REVIEW_ENABLED=true
AGENT_MODEL_TIMEOUT_SECONDS=90
```

실제 Agent 평가는 계획 의미 검토를 켠다. 설정이 꺼져 있으면 시작을 거부한다.
새 요청의 그래프 상태도 활성 설정으로 초기화되며, 스키마 2의 순수 개념 계획을 포함해 실행할 계획에는
`PLAN_REVIEW` 기록이 있는지 추가로 확인한다. 재계획 최대 2회, 필요한 답변 검토와
재작성 최대 1회는 유지한다. 모델 호출 timeout 90초는 질문 전체 제한과 별도다.

## 1. Decisions 단독 80회

저장소 루트에서 다음 명령을 직접 실행하면 유료 API를 호출한다.

```sh
npm run eval:decisions:local -- --env-file /path/to/eval.env --output /tmp/decisions-run-001
```

기존 13쌍의 정상·오류 계획을 3번씩 검사한 78회에 14번째 쌍을 한 번씩 추가한다.
서로 다른 계획은 28개이고 호출 수는 80회다. 모두 인공 입력이며 planner, DB,
backend, 브라우저를 시작하지 않는다. 정답은 Decisions 응답에서 만들지 않는다.

비용 없이 목록만 확인하려면 `agent/python`에서 다음을 실행한다.

```sh
uv run --frozen python -m evals.run_plan_review --output /tmp/decisions-plan-001
```

유료 실행 후 출력 폴더의 `results.jsonl`과 `summary.json`을 읽는다.
정상 계획을 거절한 경우, 오류 계획을 승인한 경우, 판정 불가와 API 오류를 구분한다.
각 실험에는 새로운 출력 경로를 사용해 이전 결과를 보존한다.

## 2. 회귀 테스트 · 기존 40문항

`eval:agent:local -- --suite regression`은 같은 40문항을 먼저 실제 브라우저에서 한 번씩,
다음으로 실제 backend API에서 한 번씩 실행한다. 메모리 그래프로 대체하지 않는다.
브라우저는 실제 입력·버튼·선택창을 조작하고, API는 미리 정한 사용자 선택을
실제 `NEEDS_INPUT`·선택지·revision에 맞춰 같은 요청의 resume API로 전달한다.

**입력 데이터.** Git 밖의 비공개 묶음 디렉터리에 다음 파일을 준비한다.
이미 사용한 동결 문항과 독립 정답을 그대로 재사용하며 임의로 최신 데이터에서
정답을 다시 생성하지 않는다. 이 자료는 저장소나 PR artifact에 포함하지 않는다.

| 파일 | 역할 |
| --- | --- |
| `cases.json` | 고정 40문항, 선택 Run·기준, HITL 선택, 기대 필터·정렬·수치·정답 집합과 검토 기준 |
| `runs.json` | 고정 Run의 불변 버전, 조건, 수치, 단위·분석 메타데이터. 기존 묶음은 149개, 복원 후 별도 묶음은 150개 |
| `wave-expected.json` | 원본 파형에서 독립 계산한 기대값 |
| `distribution-expected.json` | 원본 분포에서 독립 계산한 기대값·부재 이유 |
| `oracle-overrides.json` | 해당 oracle 해시와 일치하는 동결 정답 보정이 있는 경우 함께 공급 |

실행기는 문항별 oracle 해시, 40개 고유 문항과 범주 구성, 기대 검색 결과·계산을
확인한다. 다른 자료나 잘못된 정답 묶음을 사용하면 사전 검사에서 중단한다.
새 문항을 추가하는 실험은 기존 기준을 덮어쓰지 말고 별도 버전으로 준비한다.
Run 수는 각 문항의 `sourceOracle.catalogCount`와 일치해야 하며 149개·150개 묶음을 구분한다.
150개 묶음은 기존 문항을 유지하고, 복원된 원본을 독립 기준 자료와 대조한 뒤 영향을 받는
검색·비교 정답과 oracle 해시를 새 디렉터리에 동결한다. 기존 149개 묶음과 평가 기록은 보존한다.
현재 로컬 모델의 웹 40문항 기준 결과는 [별도 기록](../verification/2026-11-13-v2-local-llm-baseline-40.md)에 있다.

**앱 환경.** [로컬 개발 환경](../development.md)을 따라 별도 DB·storage의 평가용
backend와 frontend를 시작한다. 동결 자료와 같은 Run 버전을 복원한 DB와 대응 storage가
필요하다. 새로 import해 버전 UUID가 달라진 DB는 같은 기준 데이터로 취급하지 않는다.
평가용 DB에는 QUEUED/RUNNING/NEEDS_INPUT 요청이 없어야 하며, 다른 worker는 실행하지 않는다.
이 명령이 자체 worker를 시작하고 종료한다. 실제 사용자·팀 공용 앱에 연결하지 않는다.
평가 중 문항마다 새 대화를 만들고 선택 태그·기준을 설정하므로 평가 전용 앱을 사용한다.

backend는 `AGENT_MODEL_TIMEOUT_SECONDS=90`과 비밀 `AGENT_WORKER_TOKEN`을 설정한다. `v2_localLLM`의 Qwen 계획·재계획 예약은 호출당 120초이며, 나머지 역할에 공통 제한을 적용한다.
frontend의 `VITE_API_TARGET`도 해당 backend를 가리키게 한다.
연결 파일은 Git 밖에 저장하고 다음 형태로 구성한다. `container`는 이 backend가
사용하는 Docker PostgreSQL의 이름이며, DB 이름·사용자는 `kplasma`다.

```json
{
  "api": "http://127.0.0.1:8089",
  "web": "http://127.0.0.1:5179",
  "container": "your-dedicated-eval-postgres",
  "workerToken": "<same-private-token-as-backend>"
}
```

**먼저 비용 없는 사전 검사.** 저장소 루트에서 실행한다.
이 명령은 입력 자료와 80개 실행 목록만 검사·저장한다. 서버·worker·브라우저·모델에
접속하지 않으므로, 앱 연결과 모델 자격 증명이 맞는지는 유료 실행의 시작 전 검사에서 확인한다.

```sh
npm run eval:agent:local -- --bundle /path/to/private-bundle --output /tmp/agent-plan-001
```

**그다음 유료 실행.** 사전 검사와 다른 새 출력 폴더를 지정한다.

```sh
npm run eval:agent:local -- --live --bundle /path/to/private-bundle --connection /path/to/connection.json --env-file /path/to/eval.env --output /tmp/agent-run-001
```

기본은 브라우저 창을 표시한다. 화면 없이 실행하려면 같은 명령에 `--headless`를 붙인다.
live 시작 전 로컬 URL, 검토 활성 설정, 모델 키, DB에 남은 미완료 요청, backend의 Run
버전·수치·단위·분석 메타데이터를 검사한다. 불일치하면 새 질문을 접수하지 않는다.
DB export는 접수한 request UUID에 한정한 읽기 전용 쿼리다.
DB 조회 제한은 30초이며 모델 호출 제한 90초와 구분한다. 실험 중에는 코드·문항·정답을 수정하지 않는다.

새 출력 폴더만 허용하며 기존 결과를 덮어쓰거나 중단된 유료 요청을 자동 재접수하지 않는다.
도중에 중단되면 `accepted.json`과 서버의 해당 request ID를 먼저 확인한다.
새 폴더로 전체 실험을 다시 시작하는 행위도 새 유료 실행이므로 별도로 결정한다.
평가가 시작한 worker와 브라우저는 종료하지만, 사용자가 준비한 backend·frontend·DB는
종료하거나 삭제하지 않는다.

## 3. 자동개선 테스트셋 · API

| 계획 스텝 | 학습용 | 평가용 |
|---|---:|---:|
| 1 | 10 | 5 |
| 2 | 20 | 10 |
| 3 | 35 | 17 |
| 4 | 35 | 18 |
| **합계** | **100** | **50** |

비공개 문항 디렉터리에는 `learning.json`과 `evaluation.json`을 둔다.
각 문항은 질문, 사전 선택 Run과 기준, 준비한 사용자 입력, 기준 계획, 실제 실행 기대값을 포함한다.
동결 Run 목록과 문항 파일의 해시를 확인하고, API에 보낼 질문·시작 문맥·사용자 선택만 실행에 제공한다.
두 세트의 문항 수, 단계 분포, 고유 ID·질문, 기준 계획과 기대 검색 결과를 사전 검사한다.

자동개선 전 지시문으로 학습용 100문항의 첫 기준을 측정한다. 주지표는 스텝별 **`PLAN_INITIAL` 최초 계획 통과 수와 통과율**이다.
단계 ID와 독립 단계의 순서가 달라도 요청 모드, 조건과 연산자, 값의 출처, 비교·확인 대상이 맞으면 통과한다.
후보 전체를 비교할 때 임의의 정확한 개수 제한을 넣거나, 계산 결과 대신 고정 수치를 넣으면 실패로 기록한다.
최종 실행 자동 검사, Decisions 지적, 재계획 후 복구, 답변 내용 검토 필요 여부는 각자의 지표로 기록한다.

후보 지시문은 학습용에서 기준 대비 개선과 1~4스텝의 반복 회귀를 확인한 뒤 평가용에서 비교한다.
학습용 진입 수치는 기준 성적을 확인한 뒤 확정한다. 평가용에서는 기준 지시문과 선택한 수정 지시문을 같은 50문항으로 평가한다.
첫 기준 측정에는 학습용 API 요청 100건만 접수한다.

```sh
npm run eval:agent:local -- --suite automatic-improvement --mode api --split learning \
  --bundle /path/to/frozen-runs --dataset /path/to/automatic-improvement \
  --output /tmp/automatic-improvement-learning-preflight

npm run eval:agent:local -- --suite automatic-improvement --mode api --split learning --live \
  --bundle /path/to/frozen-runs --dataset /path/to/automatic-improvement \
  --connection /path/to/connection.json --env-file /path/to/eval.env \
  --output /tmp/automatic-improvement-luna-low-baseline
```

API 전용 연결 파일에는 `api`, `container`, `workerToken`이 필요하다. 전용 backend와 PostgreSQL을 준비한다.
live 명령은 `gpt-6-luna` low 계획·답변, Luna Decisions, 모델 설정과 그래프 상태의 검토 활성화를 확인한다.
`manifest.json`은 지시문·데이터·소스의 해시를, `summary.json`은 스텝별 최초 계획·실행·복구 집계를 보관한다.
`trials/<문항>-1/execution-records.json`에는 최초 계획 제출, 모든 재계획, Decisions, 계획 revision, 입력·실행 기록이 남는다.
원시 문항·Run 데이터·계획 로그는 비공개 평가 경로에 보관한다.

### 별도 평가 환경과 오프라인 확인

`agent/python`에서 경로를 직접 지정한다. 문항·정답·원본·DB 사본·환경 파일과 출력은 Git 밖에 둔다. 아래 두 명령은 모델을 호출하지 않는다. 첫 번째는 정답 계획을 고정 응답으로 재생해 입력 요청과 실행 결과를 검증한다. 두 번째는 학습용 실행 목록을 준비한다.

```sh
uv run --frozen python -m evals.verify_reference_plans --bundle "$BUNDLE" --dataset "$DATASET"
uv run --frozen python -m evals.isolated_improvement --bundle "$BUNDLE" --dataset "$DATASET" --output "$PREFLIGHT"
```

이미 전용 서버가 있다면 위의 `evals.run_flow` 경로를 쓴다. 격리 서버를 함께 시작하려면 Docker와 JDK 21을 준비하고, 두 번째 명령에 새 출력 경로와 `--live --snapshot "$SNAPSHOT" --env-file "$EVAL_ENV"`를 지정한다. **실제 유료 실행**이므로 허용한 요청 수와 계획 검토 설정을 먼저 확인한다. 승인된 외부 스냅샷의 `source.dump`와 `storage/`를 새 PostgreSQL 컨테이너와 별도 폴더에 복사한다. 미완료 요청 정리는 복원한 사본에만 적용한다. 종료 시 서버와 임시 컨테이너를 중지한다. 출력 상위 경로의 `isolated-improvement-*`에는 비공개 저장소 사본, 연결 정보와 로그가 남는다.

같은 실행기에 `--dashboard-baseline "$BASELINE" --proposal "$PROPOSAL"`을 함께 주면 기준 평가 대신 아래의 후보 검증 절차를 실행한다. 두 분할의 최소 순증은 각각 1건이다. 추가 후보를 생성하지 않으려면 `--max-followups 0`, GitHub 게시를 생략하려면 `--no-publish`를 명시한다. 회귀 재검증 비용은 별도다.

### 수정용 LLM과 지시문 사본

[계획 지시문 Markdown](../../agent/python/src/kplasma_agent/v2/plan_instructions.md)에서 문단은 `# 제목`, 규칙은 `## 고정.ID`로 관리한다. 실제 ID에는 소문자, 숫자, 밑줄과 점을 사용한다. 규칙을 다듬어도 해당 ID를 유지한다. Luna에는 규칙 ID 행을 제외한 기존 제목과 본문을 순서대로 전달한다. 기준 지시문의 해시를 그대로 유지한 문서 이전이어서 기존 100문항 로그와 비교할 수 있다.

다음 명령은 `agent/python`에서 실행한다. `BASELINE`은 완료된 일반 V2 학습 기준 평가, `DATASET`은 비공개 문항 디렉터리다. `PROPOSAL`은 새 비공개 디렉터리, `ARMS`는 전용 평가 로그의 상위 디렉터리다. 평가 로그는 평가 체크아웃 및 입력 데이터 디렉터리 밖에 둔다.

```sh
uv run --frozen python -m evals.run_plan_proposal \
  --baseline "$BASELINE" --dataset "$DATASET" --output "$PROPOSAL"
```

기본 명령은 모델 호출 없이 수정용 입력과 감사 기록을 만든다. 실제 제안을 생성할 때는 **다른 새 출력 디렉터리**를 지정하고 같은 명령에 `--generate --env-file "$EVAL_ENV"`를 추가한다. 기본 편집 모델은 `gpt-6.2-sol` high이며 출력 상한은 6,000토큰이다. `--model`, `--effort`로 모델과 추론 강도를 선택할 수 있다. 이 작업은 수정용 모델을 최대 한 번 호출한다.

| 입력 | 내용 |
|---|---|
| `rules` | 고정 규칙 ID별 문단 제목과 본문. 원래 지시문 순서대로 저장한다. |
| `failures` | 학습용에서 실패한 질문의 상대 참조, 정답 계획, 기록된 최초 계획, 재채점 차이. |
| `confirmedRegressions` | 반복 확인된 학습용 계획 오류. 해당 사례가 있을 때만 포함한다. |
| `editor-instructions.txt` | 원인 가설과 근거를 적고 일반화 가능한 기존 문구를 교체하거나 수정을 보류하도록 하는 편집 지침. |

입력 생성기는 기준 지시문·학습 문항 해시, 100문항의 ID와 시도 번호, 요청 ID, 첫 계획 모델 기록, 계획 검토 활성화를 확인한다. 전체 로그에서 첫 계획만 추출한다. 결과가 잘린 시도는 감사 기록에 남긴다. 원시 도구 결과나 평가용 문항은 편집 모델 입력에 넣지 않는다. `audit.json`에는 기준 성적과 같은 로그를 현재 채점기로 재채점한 성적을 각각 기록한다.

모델은 `action`, `rule_id`, `after`, `reason`, `failure_ids`, `success_ids`를 반환한다. 새 수정안의 `success_ids`는 빈 배열이다. `replace`이면 코드는 증거 ID와 규칙 ID를 확인하고 Markdown 사본에서 해당 규칙 본문만 교체한다. 수정 전 문구와 상위 문단은 원본에서 읽는다. `candidate.md`는 후보 Markdown, `candidate.txt`는 Luna에 전달할 전체 후보 지시문, `candidate.diff`는 렌더링된 지시문의 변경점이다. 기존 문단 기반 수정 기록도 읽을 수 있다. `no_change`면 근거만 보존한다. 결과가 유효할 때 마지막에 `result.json`이 작성된다. 중단된 디렉터리는 유지하며 같은 디렉터리에 재호출하지 않는다.

### 단계별 검증과 Draft PR

검증기는 동일 채점기로 기준본과 수정본의 첫 계획을 문항별로 비교한다. 학습용 통과 기준은 **실험자가 정한 최초 통과 건수의 순증**과 **반복 확인된 핵심 회귀 0건**이다. 학습용에서 기준본이 통과하고 수정본이 실패한 1~4스텝 문항은 두 버전에서 각각 세 번 새로 실행한다. 기준본이 세 번 모두 통과하고 수정본에서 동일한 계획 오류가 두 번 이상 나오면 회귀로 확인한다. 계획 출력이 없거나 모델 오류로 중단된 시도는 최초 계획 통과에는 실패로 집계하며, 반복된 계획 내용 오류 판정에는 쓰지 않는다. 별도 평가 50문항은 최초 통과 건수 순증과 기존 1스텝 성공 문항의 회귀 0건을 검사한다.

```sh
uv run --frozen python -m evals.validate_plan_proposal \
  --baseline "$BASELINE" --dataset "$DATASET" --proposal "$PROPOSAL" --output "$ARMS" \
  --min-learning-gain "$LEARNING_GAIN" --min-evaluation-gain "$EVALUATION_GAIN" --no-publish
```

새 자동개선은 초기 대시보드 로그를 지정해 시작한다.

```sh
uv run --frozen python -m evals.validate_plan_proposal \
  --dashboard-baseline "$INITIAL_BASELINE" --dataset "$DATASET" --proposal "$NEW_PROPOSAL" --output "$NEW_ARMS" \
  --min-learning-gain "$LEARNING_GAIN" --min-evaluation-gain "$EVALUATION_GAIN" \
  --generate-if-missing --evaluate --bundle "$BUNDLE" --connection "$CONNECTION" --env-file "$EVAL_ENV"
```

검증을 통과한 가장 최근 회차의 학습용·평가용 로그와 후보 Markdown을 자동 선택한다. 첫 실행은 초기 로그를 사용한다. 두 검증을 통과한 후보만 다음 실행의 기준본이 된다. 자동 선택한 기준본은 동일한 출력 경로로 재개할 때도 유지한다. 이전 아카이브에 후보 파일 참조가 없으면 아래의 직접 지정 방식으로 실행한다.

학습용이나 별도 평가가 미달이면 Sol이 직전 수정본의 규칙에 이어서 다음 수정안을 만들고, 검증은 실행을 시작할 때 선택한 기준본과 계속 비교한다. 편집 입력은 직전 수정본의 학습 실패와 확인된 학습 회귀를 담는다. 평가용 자료와 학습 성공 기록은 편집에서 제외한다.

기본은 이미 완료된 로그의 비교다. `--evaluate --bundle "$BUNDLE" --connection "$CONNECTION" --env-file "$EVAL_ENV"`를 추가하면 빠진 평가를 실행한다. 후보별로 학습 100건, 학습 기준 충족 시 평가 50건, 학습에서 통과→실패한 문항마다 추가 6건을 접수한다. 저장된 기준 평가가 없으면 해당 분할의 기준 평가는 한 번 실행한다. 실제 실행은 학습이나 평가가 미달일 때 기본 회차 상한 없이 다음 후보로 이어진다. `--max-followups`로 선택적 상한을 설정할 수 있다. 추가 수정안에는 규칙 ID가 있는 Markdown 제안이 필요하다. 추가 수정안은 시작한 평가 출력 아래 `followup/`, `followup-0002/` 순서로 저장한다. 두 검증 단계의 통과, 별도로 설정한 상한 도달, 편집 보류 또는 편집할 학습 실패 없음에서 해당 실행을 종료한다.

저장된 기준 미달 회차를 재개할 때는 같은 `--proposal`과 `--output`에 `--evaluate`를 붙인다. 기준본이 현재 체크아웃과 다르면 `--baseline-rulebook`으로 평가 당시의 Markdown을 지정한다. 전용 워커는 첫 계획과 재계획의 프롬프트 해시를 매번 기록한다. 불완전한 디렉터리에서 접수했던 요청은 자동 재접수하지 않는다. `rechecks/` 기록이 생기기 전에 종료된 예전 회차는 조회 전용 명령에서 당시 기준으로 표시한다.

두 분할의 기준을 충족하면 GitHub의 `main`에 `에이전트 자동개선 N회` Draft PR을 자동으로 제출한다. 회차 번호는 같은 비공개 작업 디렉터리의 완료 기록에 저장된다. GitHub 접근에는 대상 저장소 Contents 및 Pull requests 쓰기 권한이 있는 `GH_TOKEN`, `GITHUB_TOKEN` 또는 로컬 Git 자격 증명이 필요하다. `--no-publish`를 주면 결과 확인에서 멈춘다. 이미 검증한 회차의 PR만 올릴 때는 `--evaluate` 없이 실행하면 저장된 평가 기록을 읽는다.

게시 코드는 GitHub REST API로 원격 기준 소스를 검사하고 Markdown에서 선택한 규칙만 변경됐는지 확인한다. 원격 기준이 Markdown 이전 형식이고 평가한 원본과 일치하면 해당 지시문 문자열만 바꾼다. 변경한 파일 하나로 Git tree·commit·작업 브랜치를 만든 다음 `POST /repos/{owner}/{repo}/pulls`를 호출한다. PR 본문에는 합계만 포함한다. 동일 기준 커밋·동일 후보의 재시도는 기존 PR을 찾는다. 팀이 변경을 승인·병합하고 해당 버전을 배포하면 운영 워커가 새 지시문을 사용한다.

기준본을 직접 고정해 저장된 평가를 재현하려면 `--baseline`에 학습용 로그, `--evaluation-baseline`에 평가용 로그, `--baseline-rulebook`에 해당 Markdown을 지정한다. `--dashboard-baseline`으로 회차를 같은 이력에 넣을 수 있다. 자동 선택은 기준본과 같은 저장소의 이전 PR 번호를 함께 읽는다. 직접 고정할 경우에는 `--parent-pr`로 이전 PR을 지정할 수 있다. 기존 인라인 지시문을 담은 이전 PR이 검증된 상태로 열려 있으면 그 커밋 위에 새 수정본을 커밋하고 Draft PR 대상은 `main`으로 둔다.

### 자동개선 관리자 대시보드

저장소 루트에서 `node scripts/agent/dashboard-smoke.mjs`로 합성 화면의 회차 선택, 지표 전환과 입력 표시를 390·800·1008·1440px에서 확인한다. npm 의존성과 Playwright Chromium이 필요하다.

`agent/python`에서 기존 학습 기준 평가 로그 디렉터리를 지정한다.

```sh
uv run --frozen python -m evals.admin_dashboard --baseline "$BASELINE"
```

실행한 컴퓨터에서 `http://127.0.0.1:8786`을 열면 대시보드가 바로 표시된다. 관리자 앱은 로컬 주소에서만 요청을 받으며 기존 서비스의 API나 DB 연결이 필요 없다.

기준 회차는 기존 로그에서 읽는다. 이후 `evals.validate_plan_proposal`이 종료하면 같은 기준 로그 옆 `dashboard-<기준 로그 디렉터리명>`에 회차 기록을 저장한다. 원본과 수정본의 평가 지표, 수정용 LLM 입력 및 지침, 문단 선택 이유, 수정 전후 문구와 PR 링크를 확인할 수 있다. 브라우저는 5초마다 새 기록을 확인한다. 회차 기록은 평가 로그와 함께 비공개 경로에 보관한다.

도구별 지표는 고유 실행 ID를 기준으로 집계한다. 검증 완료와 정상적인 검색 결과 0건은 성공에 포함하고 부분 결과, 실패, 결과 미확인 건수도 표시한다. 실행 시간은 새 평가 워커에서 결과 계산과 검증까지 계측한 호출의 평균이다. 기존 로그의 미측정 시간은 `—`로 표시한다. 공유 모델 호출의 입력·출력 토큰은 기록된 호출 단계별로 집계한다.

회차 목록과 결과 카드에는 학습 미달 또는 평가 미달이 표시된다. 결과 카드에서 해당 회차의 학습용·평가용 통과 기준과 최소 순증 미달, 반복 핵심 회귀, 1스텝 회귀 중 해당하는 이유를 볼 수 있다. 스텝별 표는 학습용·평가용 수정본의 최초 계획 통과 건수와 기준본 대비 증감을 나란히 표시한다. 표 위에는 실제 사용한 기준본의 회차를 표시한다. 기존 기록은 재사용한 평가용 실행에서 기준본 회차를 확인한다. 상세 점수 카드의 지표 보기에서 학습용·평가용 실행을 선택하면 전체 점수, 스텝별 최초 계획 막대, 스킬 실행 표와 모델 토큰 표를 볼 수 있다. 회귀 재검증 표에는 문항별 기준본·수정본의 최초 계획 통과 횟수와 반복된 오류가 표시된다.

## Phoenix와 실패 토큰 관측

실제 평가에서도 `PHOENIX_COLLECTOR_ENDPOINT`, `PHOENIX_API_KEY`, `PHOENIX_PROJECT_NAME` 설정을 worker에 전달한다. Phoenix 사용 시 사전에 모델을 호출하지 않는 연결 trace로 수신을 확인한다. Decisions 단독 실행도 동일한 tracing 초기화·종료를 사용한다.

Responses의 성공·실패·출력 한도 종료 모두 상태, 설정한 `maxOutputTokens`, 제공자가 반환한 입력·출력·추론 토큰과 raw usage를 기록한다. 출력 한도로 잘린 원문과 응답 상태는 오류를 발생시키기 전에 Phoenix에 남기고, 실패한 모델 시도에도 usage와 정제된 response를 저장한다. 로컬 `execution-records.json`에서 같은 내용을 확인할 수 있다. 스트림 종료 응답을 받지 못하면 확보한 텍스트까지만 남기고 usage는 미확인으로 둔다. 타임아웃·연결 실패에서 제공자가 토큰을 반환하지 않았으면 0으로 간주하지 않는다. HTTP 인증 정보와 임의의 provider 오류 메시지, API 키와 판단 메모는 전송하지 않는다.

Phoenix는 실행·복구의 정답이나 상태 저장소로 쓰지 않는다. 토큰량은 제공자 값과 상한을 구분하며, 출력 토큰에는 추론 토큰이 포함될 수 있으므로 본문 길이만으로 한도 초과를 단정하지 않는다. 설정한 상한은 늘리지 않고 역할별 실제 값을 보고한다.

출력 한도 초과 후 복구도 동일 질문 내부의 재계획이며 별도 평가 1회로 세지 않는다. 재계획 입력의 `generation_failure`는 종료 원인·usage·공백 길이·잘린 인수의 짧은 끝부분을 포함한다. 전체 원문은 로컬 모델 시도와 Phoenix에서 확인한다. 코드 오류 후 `rejected_plan`·`validation_error`, 작성 오류 후 `rejected_draft`가 전달됐는지도 호출 기록으로 확인한다. 전 회차와 비교할 때 문항·정답·데이터 버전을 유지하고, 자동 점수와 독립 답변 검토 결과를 분리한다.

## 산출물과 점수 읽기

- `manifest.json`: 입력 해시, 실제 worker 소스 해시, 모델·검토·timeout과 실행량.
- `matrix.json`: 웹 40 / API 40의 예정 목록.
- `results.jsonl`, `summary.json`: 웹/API별 자동 정답 검사와 잠정 재계획 집계.
- `trials/<문항>-<반복>/accepted.json`: 접수 직후 ID. 재실행 전에 확인한다.
- 각 trial의 `result.json`, `execution-records.json`: 최종 응답, 도구·HITL·계획·모델 호출 기록.
- 웹 trial의 화면 캡처·DOM·ARIA·trace: 390/800/1008/1440px와 새로고침 복원 증거.

`summary.json`의 `gradingStage=deterministic_only`는 자동 검사 단계라는 뜻이다.
`answerReviewRequired`가 표시된 설명·혼합 답변은 근거·해석·단위 한계를 독립 검토한 뒤
최종 내용 통과 여부를 확정한다. 내부 Decisions PASS를 정답으로 복사하지 않는다.
명령의 정상 종료도 최종 답변 품질이 전부 통과했다는 뜻이 아니다.

계획 재계획 없음, Decisions 지적 후 재계획, 코드·실행 오류 후 재계획을 구분한다.
`provisionalRecovery`는 자동 정답 기준 잠정 분류이며 최종 답변 검토가 실패하면
복구 성공으로 확정하지 않는다. 답변 재작성은 별도 축이고, 계획 재계획이 없더라도
답변 재작성이 있었으면 모든 단계를 첫 시도에 통과했다고 보고하지 않는다.

화면 자동 검사의 `browserAutomatedUiPass`는 답변 정확도와 별도다.
틀린 답변이나 실패 안내도 정상적으로 표시될 수 있다. 가로 넘침·수식·표·차트의
자동 규칙 외에 모바일 가독성과 실제 차트 내용은 캡처와 원본 근거를 직접 확인한다.
API 전용 결과의 실제 화면까지 추가 검증한 것으로 표시하지 않는다.

기존 `npm run test:e2e:live`는 인공 Run의 소규모 웹 연결 검사이고,
`python -m evals.run_v2 --live`는 인공 Run을 사용하는 160회 메모리 그래프 모델 비교다.
두 명령을 위 웹/API 80문항 평가와 같은 실험으로 집계하지 않는다.

CI는 평가기·HITL·복구 분류를 인공 응답으로 검사하며 두 유료 명령을 자동 실행하지 않는다.
내부 평가의 집계 성적과 재현 방법은 문서·PR에 기록할 수 있다. 실제 Run 데이터,
사용자 원문을 포함한 평가 파일·trace·스크린샷과 비밀값은 GitHub Actions·PR artifact에 올리지 않는다.


## 웹 일부 문항 실행

`evals.run_flow`는 전체 40문항 은행을 검증한 뒤 `--mode browser --limit 5`로 첫 5문항만 선택할 수 있다. 기본값은 기존 40 browser + 40 API다. manifest·진행·완료 검사는 선택한 행렬의 실제 개수를 사용하며 실패 문항을 자동 재접수하지 않는다.

이번 llama.cpp 구성 비교는 Q01~Q05 각 1회, API 모드 접수 0회로 제한한다. 기존 같은 다섯 문항의 자동 통과는 1/5이며 전체 성적 5/40과 구분한다. [전환·평가 계획](../plans/2026-11-13-001-v2-local-llm-llamacpp-thinking-web5.md)을 따른다.
