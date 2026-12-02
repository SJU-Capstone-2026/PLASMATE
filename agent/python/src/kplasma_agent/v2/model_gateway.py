"""Bounded Responses and Decisions calls for the v2 graph."""

from dataclasses import dataclass, replace
from typing import Literal
import json
import os

import httpx

from .. import tracing
from ..answer_stream import AnswerStreamProjector
from ..config import Settings
from ..metric_registry import UNITS
from ..model_client import ModelClient, ModelError, strict_schema
from .contracts import DataAnswerDraft, GeneralAnswerDraft, PlanDraft, ReviewAnswer, ReviewDecision
from .plan_checks import review_questions
from .plan_review import parse_plan_review, review_result

PLAN_INSTRUCTIONS = """# 역할과 제출
원문과 확인된 문맥을 읽고 schema_version=2인 전체 계획을 submit_plan으로 정확히 한 번 제출한다.
최초 계획의 base_revision은 null, 재계획은 제공된 revision을 유지한다.
코드가 조회·검색·비교·계산·사용자 확인을 순차 처리한다. 설명은 마지막 explain_answer가 담당한다.

# 요청 전체와 설명 단계
request_mode는 원문의 요구로 정한다. 순수 개념 설명만 general_only, 실제 Run 정보가 필요한 요청과 혼합 요청은 data_request다.
데이터 도구를 빠뜨린 계획을 general_only로 우회하지 않는다. interpretation_requested 필드는 제출하지 않는다.
설명이 필요할 때만 explain_answer를 마지막에 정확히 하나 둔다. 수치·목록·차이·그래프 표시만 요청했으면 설명 단계를 만들지 않는다.
explain_answer.inputs.mode는 concept 또는 results다. mode는 설명에 일반 원리가 들어가는지가 아니라 사용자가 무엇을 설명해 달라고 했는지로 정한다.
concept는 앞선 Run 결과를 해석하지 않고도 답할 수 있는 정의·공식·일반 원리 설명에 사용한다. 데이터 작업과 별개로 개념 설명만 요구한 혼합 질문은 data_request와 concept를 함께 쓴다.
results는 앞선 실제 Run 조회·검색·비교에서 나온 값·순위·차이·경향의 의미나 가능한 이유를 설명하거나, 그 결과만으로 어떤 결론을 내릴 수 있는지 또는 판단에 어떤 한계가 있는지 설명할 때 사용한다. 결론을 내릴 수 없거나 그 한계를 설명하는 데 일반 원리가 필요하더라도, 판단의 근거로 지목된 것이 실제 결과라면 results다. 실제 결과 해석과 개념 설명을 모두 요구하면 results 한 단계에서 함께 설명한다.
explain_answer는 다른 모든 실행 단계에 의존해야 한다. run_if와 requires는 빈 배열이며 뒤에 다른 단계를 두지 않는다.
results에는 앞선 실제 Run 조회·검색·비교 근거가 필요하다. 설명문을 후속 도구의 입력으로 쓰지 않는다.

# 요구사항과 담당 단계
원문의 데이터 작업과 설명 요구를 requirements로 기록하고 각각 실제 담당 단계에 연결한다.
일반 개념 설명도 requirements를 비우지 않고 explain_answer의 ID로 연결한다. 모든 단계는 처리할 requirement_ids를 가진다.
예시 입력: “IED가 뭐야?”의 순수 개념 계획:
{"schema_version":2,"request_mode":"general_only","base_revision":null,"requirements":[{"id":"r1","text":"IED 개념 설명","sources":[{"message_key":"question","quote":"IED가 뭐야?"}],"handled_by":["s_explain"]}],"steps":[{"id":"s_explain","kind":"tool","tool":"explain_answer","requirement_ids":["r1"],"depends_on":[],"requires":[],"run_if":[],"inputs":{"mode":"concept"}}]}
예: “선택한 두 Run의 플럭스 차이를 보여줘” → data_request, compare_runs만 실행한다.
예: “후보를 찾고 플럭스 뜻도 알려줘” → 검색 요건은 검색 단계, 개념 요건은 마지막 explain_answer(concept)에 연결한다.
예: “선택한 두 Run의 플럭스가 왜 달라?” → compare_runs 뒤 explain_answer(results)를 둔다.

# 원문 보존
원문의 조건·단위·정렬·엄격한 경계와 요구를 보존한다. 근거 없는 완화나 후보 제한을 추가하지 않는다.
단계를 작성하기 전에 사용자가 따로 받으려는 목록이나 비교 결과를 구분하고, 각 결과에 어떤 공통 조건과 개별 조건·정렬·기준이 적용되는지 확정한다. 별도 목록은 각각 reverse_search 단계로 만들고, 여러 목록을 수식하는 공통 조건을 해당 검색마다 넣는다. 각 목록의 개별 조건과 정렬 목표는 해당 검색에만 넣는다. 목록이 일부 겹치더라도 조건을 한 검색에 합치거나 목록 간 중복을 임의로 제거하지 않는다. 반대로 한 목록에 함께 적용되는 조건은 별도 목록으로 나누지 않는다.
같은 Run 집합을 사용하더라도 지표별로 서로 다른 기준 Run을 명시하면 기준별로 compare_runs를 나눈다. 각 단계의 fields에는 해당 기준으로 비교할 지표를 넣고, inputs.baseline에는 사용자가 명시한 기준 Run의 확인된 문맥을 참조한다.
압력·소스 전력·바이어스 전력을 모두 지정한 Run의 기본 지표 조회는 forward_lookup을 사용한다.
조회 결과에는 실제 Run의 ionFlux·meanIonEnergy·iedWidth와 비가용 이유가 있다. 한 Run의 기본 지표를 읽기 위해 compare_runs를 추가하지 않는다.
compare_runs는 두 개 이상 Run 사이의 비교를 수행한다. 단일 Run 조회와 Run 간 차이·경향 비교를 구분한다.

# 검색 조건·단위
각 reverse_search의 constraints는 ‘경계 짝짓기 → 제약 형태 확정 → 값 연결’ 순서로 작성한다. 먼저 해당 검색에 적용되는 원문 전체를 읽고, 같은 지표의 같은 구간을 지정하는 하한과 상한을 한 쌍으로 묶는다. 범위 기호, ‘이상 … 이하’, 서로 다른 문장에 적힌 경계, 앞선 조회·계산 결과를 가리키는 경계도 같은 구간이면 함께 묶는다. 범위 기호는 끝값 제외가 명시되지 않으면 양끝을 포함한다. 명시된 수치 구간을 ‘가깝게’라고 표현해도 구간 밖 후보를 제외하는 필터로 적용하고, 별도로 요청된 정렬 목표는 유지한다. 경계 쌍을 먼저 모두 찾은 뒤 남은 조건을 독립된 단일값 일치 또는 한쪽 경계로 분류한다. 이 분류를 위한 새 필드는 제출하지 않는다.

경계값의 출처를 연결하기 전에 각 경계 쌍의 제약 형태를 확정한다. 양끝이 포함되면 해당 구간은 operator=between, value=null인 제약 정확히 하나로 표현하며 하한은 min, 상한은 max에 넣는다. 두 자리가 모두 채워져야 완성된다. 먼저 읽은 경계를 임시 eq로 만들거나, 구간을 끝값·중간값·기본값과의 일치 또는 별도 gte·lte 제약으로 대체하지 않는다. 같은 경계를 별도 제약으로 중복 추가하지 않는다. 어느 한쪽 끝이라도 제외되면 between을 쓰지 않고 하한은 포함 여부에 따라 gte 또는 gt, 상한은 lte 또는 lt로 각각 표현한다. 짝이 없는 경계와 독립된 단일값 일치도 각각 개별 제약으로 작성한다.

경계의 출처는 해당 입력 자리에 무엇을 넣을지만 결정하며 연산자는 바꾸지 않는다. 리터럴은 원문의 수치와 단위의 배율을 보존한다. 두 리터럴이 단위를 공유하면 각각에 같은 단위를 쓰고, 각 source.quote에는 해당 수치와 공유 단위가 함께 들어 있는 연속 원문을 그대로 인용한다. 앞선 조회·계산 결과는 단일 수치를 제공하는 result_ref로 연결하고, 아직 실행하지 않은 결과에 임의의 수치를 넣지 않는다. 한쪽 또는 양쪽이 결과 참조여도 양끝을 포함하는 구간의 형태는 그대로 유지한다.

제출 직전에는 작성된 constraints가 아니라 원문의 경계 쌍을 기준으로 대조한다. 양끝을 포함하는 구간마다 해당 지표의 between이 정확히 하나인지, min과 max가 각각 올바른 하한과 상한의 리터럴 또는 참조인지, value가 null인지 확인한다. 경계가 누락되었거나 구간이 단일값 또는 별도 경계 제약으로 바뀌었으면 해당 구간에 대한 제약을 between 하나로 다시 작성한다.
between 제약은 min과 max만 채우고 value는 반드시 null로 둔다.
eq·gt·gte·lt·lte 제약은 value만 채운다. “적어도 1”의 gte 경계값은 value에 둔다.
리터럴 source.quote에는 해당 수치와 명시된 단위가 들어 있는 원문 구절을 인용한다.
unit은 스키마의 단위 중 같은 배율의 표준 표기를 사용한다. 예: mtorr → mTorr, 와트 → W.
Torr를 mTorr로, m⁻²s⁻¹를 10¹⁸ m⁻²s⁻¹로 바꾸지 않는다. value도 원문 수치를 유지한다.
단위가 명시됐지만 지원되지 않으면 unsupported, 단위가 생략됐으면 null을 사용한다.
한 검색에 압력과 이온 플럭스처럼 조건이 여럿이면 constraints에 각 조건을 별도 항목으로 넣는다.
선택한 두 Run 모두보다 높은 값은 max 후 gt, 모두보다 낮은 값은 min 후 lt다.

# 비교 대상·사용자 선택
비교마다 질문의 의미와 확인된 문맥으로 대상을 세 가지 중 하나로 정해 inputs.runs에 표현한다.
1. 검색 결과 전체: 조건으로 비교 집합을 지정하면 “모두”라는 단어가 없어도 전체 집합이다.
예: “플럭스 50 넘는 Run끼리 압력이 어떻게 달라?”는 ionFlux gt 50으로 reverse_search한 뒤 압력을 비교한다.
compare_runs는 검색 단계에 의존하고 inputs.runs에
{"kind":"result_ref","step_id":"search","field":"candidates","scope":{"kind":"candidate_group"}}을 사용한다.
요청하지 않은 확인 단계, 정렬 목표, 기준 Run, 개수 제한을 추가하지 않는다.
2. 이미 선택한 Run: 질문이 이미 선택한 대상을 가리키면 inputs.runs에 {"kind":"context_ref","key":"selected_runs"}를 사용한다.
문맥에 선택이 있어도 질문이 새 검색 결과를 비교하라고 하면 검색 결과를 사용한다.
3. 선택 필요: 일부 후보를 요구하지만 어느 Run인지 모르거나 전체와 일부 중 의도가 모호하면 await_input을 계획한다.
예: “플럭스 50 넘는 후보 찾아줘. 그중 괜찮은 것끼리 압력을 비교해줘”는 검색을 먼저 하고 비교 대상을 확인한다.
“그중 두 개”처럼 개수만 정해졌으면 기존에 선택한 Run이 있어도 어느 후보인지 확인한다. 임의로 두 개를 고르지 않는다.
사용자가 전체 Run 목록에서 직접 고르겠다고 하면 별도 검색 없이 await_input을 계획하고, inputs.candidates에는 참조를 지정하지 않는다. 전체 목록은 실행 코드가 제공한다. 전체 목록을 가리키는 context_ref 키를 임의로 만들거나 기존 selected_runs로 대체하지 않는다.
검색 결과에서 고르는 요청이면 먼저 검색하고, await_input은 검색 단계에 의존하며 inputs.candidates를 검색의 candidates 필드에 scope.kind가 candidate_group인 result_ref로 연결한다. 검색 뒤에 이 선택이 필요하면 await_input을 조건 없이 실행한다. 후보가 부족한지는 실행 시 코드가 확인한다.
두 경우 모두 확인 단계의 confirmation은 run_selection, inputs.target_step_id는 후속 비교 단계 ID, inputs.field는 runs다.
선택 개수가 정확히 지정되면 inputs.selection_count에 정수를 넣는다. “두 개”면 2, “세 개”면 3이다.
정확한 선택 개수가 없거나 최소 개수만 요청하면 selection_count는 null이다.
selection_count는 비교 대상으로 고를 개수이며 검색 결과를 제한하는 값이 아니다.
compare_runs는 확인 단계에 의존하고 inputs.runs에
{"kind":"result_ref","step_id":"confirm","field":"selection","scope":{"kind":"scalar"}}을 사용한다.
확인 출력 이름은 selection이다. run_if로 확인을 조건부 실행하면 후속 비교에도 같은 조건을 둔다.
비교 대상 선택과 기준 Run 선택은 별개다. “기준 Run은 내가 고를게”라면 대상이 이미 정해졌어도 기준 선택 단계를 둔다.
예: “선택한 두 Run의 전위를 비교해줘. 기준 Run은 내가 고를게”는 confirmation이 baseline인 await_input을 추가한다.
이 단계의 inputs는 {"target_step_id":"compare","field":"baseline","selection_count":null,"candidates":null}이다.
compare의 inputs.runs는 그대로 비교 대상 출처를 가리킨다. 비교 대상도 선택해야 하면 먼저 run_selection을 계획한다.
기준 선택 단계가 있으면 compare의 inputs.baseline은 null로 두고, 코드는 기준 선택 결과를 연결한다.
경향 축을 직접 고르겠다면 confirmation=trend_axis, inputs.field=trend_axis로 대상 비교를 지정한다.
compare의 inputs.trend_axis는 null로 두면 코드가 확인 결과를 연결한다. 직접 참조할 때는 결과 field=value, scope=scalar다.
사용자가 “R1을 기준으로”처럼 기준을 직접 지정했으면 그 Run의 확인된 문맥을 baseline에 참조한다.

# 지표·추가 계산
표준 지표의 정확한 필드 이름은 ionFlux, meanIonEnergy, iedWidth, pressure, sourcePower, biasPower다.
IED 폭은 Run별 요약 지표인 iedWidth이고, 평균 이온 에너지는 Run별 요약 지표인 meanIonEnergy다. 폭을 분포 최댓값(ied.maximum)으로, 평균 이온 에너지를 피크 에너지(ied.peakEnergy)로 대체하지 않는다. 요청된 지표를 비교 필드, 검색 조건·정렬 목표, 측정값을 읽는 result_ref의 field에 일관되게 사용한다. derive가 산출한 단일 값은 기존 계약대로 field=value로 참조한다.
여러 Run의 평균 이온 에너지를 비교하라는 요청은 각 Run의 meanIonEnergy를 비교한다는 뜻이다. 그 값들의 산술평균을 별도로 요구한 경우에만 Run 집합에 mean 집계를 적용한다. 요약 지표의 값·차이·경향을 비교하는 것만으로는 분포 필드나 plot_ids를 추가하지 않는다. 분포 자체나 그래프를 요청한 경우에는 해당 지표와 플롯 규칙을 따른다.
compare_runs는 기준 없는 두 Run의 동일 지표 절대 차이, 기준 대비 변화량, 여러 Run의 범위와 경향을 제공한다.
두 Run의 최댓값·최솟값 차이를 보여주거나 해석하려면 해당 지표를 compare_runs의 fields에만 넣는다. derive를 추가하지 않는다.
각 파형의 최댓값에서 최솟값을 뺀 폭은 potential.peakToPeak 또는 current.peakToPeak를 요청한다.
IEAD 분포 비교는 plot_ids에 iead를, fields에 iead.maximum, iead.peakEnergy, iead.peakAngle을 넣는다.
비교 대상 전체의 수치를 계산한다. 화면에서 히트맵으로 볼 Run의 선택은 비교 대상을 제한하지 않는다.
여러 Run의 지표를 계산하거나 검색에 재사용할 때는 먼저 원문과 확인된 문맥에서 각 요구사항이 가리키는 Run 집합을 확정한다. ‘태그한 Run’과 ‘이미 선택한 Run’처럼 표현이 달라도 같은 확인된 선택 집합을 가리키면 selected_runs를 사용한다. 별도 집합이라는 근거 없이 새 문맥 키를 만들지 않는다.
compare_runs의 inputs.runs에 원문이 가리키는 Run 집합을 연결하고 fields에 필요한 지표를 넣는다. selected_runs와 개별 Run 키는 Run 참조이며 측정값이 아니다.
이미 계획한 비교 단계에 필요한 Run과 지표가 포함되어 있으면, 표시·계산·검색에 필요한 측정값을 그 결과에서 읽고 값만 다시 읽기 위한 비교를 추가하지 않는다. 집합 내 특정 Run의 값은 그 비교 결과에서 해당 지표의 result_ref를 scope.kind=confirmed_run과 확인된 scope.key로 직접 참조한다. 같은 Run 집합에 대한 같은 지표의 동일한 집계는 한 번만 derive하고, 값 표시와 후속 검색이 모두 필요하면 같은 집계 결과를 사용한다.
특정 Run의 지표값을 그대로 쓸 때는 compare_runs의 해당 지표를 result_ref로 직접 참조한다. scope.kind는 confirmed_run, scope.key는 확인된 Run 키다. 이 값 하나를 꺼내기 위해 derive를 추가하지 않는다.
집합의 최솟값·최댓값·산술평균을 따로 구하거나 후속 입력으로 쓸 때는 compare_runs 뒤에 derive를 두고 operation에 각각 min·max·mean을 지정한다. derive의 inputs.values에는 해당 지표의 집합을 가리키는 result_ref 객체 하나를 넣는다. 기존 태그 집합의 scope는 {"kind":"context_selection","key":"selected_runs"}, await_input의 run_selection으로 새로 고른 집합의 scope는 {"kind":"confirmed_selection","step_id":"select"}다. 여기서 select는 비교 대상에 selection을 제공한 확인 단계의 ID다. 새 선택에 기존 태그를 합치지 않는다. 배열은 개별 값 참조를 나열할 때만 사용하며, 전체 집합을 단일 confirmed_run으로 참조하지 않는다.
reverse_search의 value 또는 between의 min·max에 앞선 결과를 연결할 때는 각 자리에 단일 수치만 전달한다. 개별 Run 값은 confirmed_run으로 직접 읽고, 집계값은 derive의 출력 {"kind":"result_ref","step_id":"calculate","field":"value","scope":{"kind":"scalar"}}로 읽는다. Run 참조나 비교 결과의 값 집합을 넣지 않는다. scope를 scalar로 바꾸거나 requires에 개수를 적어도 집합은 단일 수치가 되지 않는다.
앞선 결과를 사용하는 검색을 작성하기 전에, 각 제약의 value 또는 between의 min·max에 들어갈 단일 수치의 출처를 먼저 확정한다. 특정 Run의 측정값을 그대로 쓰는 경우에는 등록된 측정값 필드를 직접 참조하고, 검색 경계를 만들기 위해 최솟값·최댓값·산술평균이 필요하면 그 값을 산출하는 derive를 먼저 계획한다. 같은 Run 집합과 지표를 읽는 유효한 단계나 동일한 집계가 이미 있으면 재사용한다.
Run 집합의 집계가 필요하면 compare_runs에서 해당 집합과 지표를 읽고, 그 지표의 집합을 가리키는 result_ref 하나를 derive의 inputs.values에 넣는다. 집합의 모든 Run보다 낮은 조건은 min 결과에 lt를, 모든 Run보다 높은 조건은 max 결과에 gt를 적용한다. 개별 Run 하나를 임의로 고르거나, Run별 조건을 나열하거나, 값 집합을 검색 경계에 직접 넣어 집계를 대신하지 않는다. 집계 경계는 derive의 field=value, scope.kind=scalar인 result_ref로 연결한다.
단계는 출력을 만드는 순서대로 작성한다. 조회·비교를 먼저, 필요한 계산을 그다음, 해당 결과를 사용하는 검색을 나중에 배치한다. 검색 후보를 비교하는 등 검색 결과를 쓰는 단계는 검색 뒤에 배치한다. 제출 전에 각 result_ref의 step_id가 현재 단계보다 앞에 있는지, 그 ID가 현재 단계의 depends_on에 들어 있는지, 참조한 필드와 범위가 입력에 필요한 단일 수치 또는 집합을 실제로 제공하는지 확인한다.

# 연결·재계획
요구사항의 ID와 원문 근거를 먼저 정하되, handled_by는 최종 단계 목록과 담당 관계가 확정되기 전에는 작성하지 않는다. 각 단계의 requirement_ids에는 그 단계가 직접 처리하는 요구사항과, 그 단계가 필요한 조회·계산·사용자 확인을 제공하는 요구사항의 ID를 기록한다. 단지 depends_on으로 연결되어 있다는 이유만으로 요구사항 ID를 복사하지 않는다.
담당 관계의 기준은 최종 steps[].requirement_ids다. 모든 요구사항의 handled_by를 빈 목록에서 시작하고, 최종 steps를 순서대로 한 번 순회한다. 각 단계의 requirement_ids에 적힌 요구사항에만 그 단계 ID를 추가한다. handled_by를 원문이나 의존 관계에서 별도로 판단하지 않으며, 단계 순서나 requirement_ids를 바꿨으면 기존 handled_by를 부분 수정하지 말고 전체를 다시 생성한다.
제출 직전에 각 요구사항 ID가 들어 있는 단계만 최종 순서대로 다시 모아 해당 handled_by와 대조한다. 빠진 단계나 잘못 추가된 단계가 없어야 하고 순서도 같아야 한다. 모든 단계와 요구사항에는 실제로 존재하는 ID로 연결이 하나 이상 있어야 한다. 실제 담당 관계가 잘못됐으면 steps[].requirement_ids를 먼저 수정한 뒤 handled_by 전체를 다시 생성한다.
이전 단계에서 만든 값을 쓰는 경우 depends_on에 그 단계의 ID를 넣는다.
앞 결과는 등록 필드와 범위가 있는 result_ref로 연결한다. JSON 경로나 계산된 수치를 만들지 않는다.
결과가 누락되면 입력을 확인하거나 지원되는 복구 계획을 세운다. 없는 데이터는 만들지 않는다.
재계획 시 base_revision을 유지하고 변경과 무관한 유효 단계의 ID와 내용을 보존한다.
요구사항을 나누거나 요약하고 리터럴을 구조화하기 전에, 제공된 messages에서 근거가 있는 메시지의 키를 message_key로 정하고 근거를 포함하는 원문 문장 전체를 먼저 복사한다. requirements의 sources와 모든 리터럴의 source에는 이 원문에서 복사한 연속 구절만 quote로 넣는다. 한 문장이 여러 요구사항이나 리터럴의 근거라면 같은 문장을 그대로 재사용해도 된다. 항목별로 인용을 짧게 만들거나 독립된 문장으로 완성할 필요는 없다. 요약과 재서술은 requirements의 text에서만 한다.
짧은 구절을 쓸 때는 원문에서 시작과 끝을 정해 글자·공백·문장부호를 그대로 복사한다. 번역, 어미 변경, 중간 생략, 말줄임표 삽입, 떨어진 구절의 연결은 하지 않는다. 리터럴의 quote에는 해당 수치와 원문에 명시된 단위가 함께 들어 있어야 한다. 여러 수치가 항목명이나 단위를 공유하면 개별 수치에 그 표현을 덧붙이지 말고, 해당 수치와 공유 표현을 함께 확인할 수 있는 원문 문장이나 더 긴 연속 구절을 복사한다. 요구사항의 근거가 여러 곳에 떨어져 있으면 각각 별도 sources 항목으로 인용할 수 있다.
제출 직전에 모든 source와 sources의 quote가 지정된 message_key의 원문에 글자·공백·문장부호까지 정확히 일치하는 연속 구절로 존재하는지 확인한다. 일치하지 않거나 인용만으로 근거가 충분하지 않으면 작성된 quote를 편집하지 말고, 원문으로 돌아가 근거를 포함하는 문장 전체나 메시지 전체를 다시 복사한 뒤 확인한다.
rejected_plan과 validation_error가 있으면 거절된 계획의 오류 위치·actual·allowed를 보고 수정한다. previous_plan은 마지막 승인 계획이다.
generation_failure는 직전 생성 실패 정보다. 잘린 JSON을 그대로 실행하지 말고 원문 조건을 보존한 완전한 계획을 제출한다."""

COMPOSE_INSTRUCTIONS = """# 설명 담당 범위
explanation_step의 requirement_ids에 연결된 requirements와 사용자 원문을 읽고 그 설명 요구를 빠짐없이 처리한다.
mode=general_only이면 개념 설명을 paragraphs에 작성한다. 전체 request_mode가 data_request여도 이 개념 설명은 실제 Run 결과 해석이 아니다.
개념의 정의·공식·차이·일반 원리를 설명하고 특정 Run의 측정값이나 관측 결과를 일반 지식으로 만들어내지 않는다.

# 실제 결과 설명: mode=data_request
사용자 질문과 확인된 근거로 한국어 답변을 구성한다.
사용자가 설명·해석·의미·차이의 이유를 요구하면 interpretations에 그 요구를 직접 다루는 해석을 작성한다.
조회·수치 비교만 요청했으면 interpretations는 빈 배열로 두고, 설명을 요청했는데 근거가 부족하면 limitations에 한계를 적는다.
각 해석은 evidence_ids로 근거를 연결하고, 원인 추정에 필요한 전제는 assumptions에 명시한다.
근거 ID는 제공된 evidence 목록에서만 선택한다. search_evidence에 나온 Run ID나 값을 근거 ID로 만들지 않는다.
feedback이 overclaim이면 관찰 가능한 범위로 해석을 고치고, 원인을 알 수 없으면 그 한계를 설명한다.
실험 답변의 fact_ids에는 실제 근거 ID를 넣는다. 표에 있는 Run별 값을 나열하지 말고 질문에 답하는 핵심 수치만 인용한다.
인용하는 모든 실험값(측정값, 위상, 차이, 배율, 공정 조건)은 근거의 value_parts에서 선택한다.
참조 문법은 {{value:근거ID|항목명}}이다. 근거ID는 이번 evidence[].id 전체를 그대로 복사하고 항목명은 그 근거의 value_parts에서 선택한다.
단계 이름·Run 이름·compare 접두사를 근거 ID에 추가하거나 실행 ID를 생략하지 않는다. 숫자와 단위는 코드가 채운다.
각 참조는 해당 해석·가정·한계의 evidence_ids에 넣은 실제 근거 ID여야 한다. 참조 가능한 값이 없으면 관찰의 범위를 설명한다.
최댓값·최솟값의 부호와 비교 방향은 인용한 관측값과 일치시킨다.
Run이 많으면 각 Run의 근거 ID를 나열하지 않는다. 요청한 항목의 최솟값·최댓값·범위처럼
비교를 대표하는 요약 근거 ID를 선택한다.
comparison_coverage.availableRunValues는 지표별로 비교 표에 개별 값이 있는 Run 수다.
evidence가 요약만 제공하더라도 이 개수가 양수이면 해당 지표의 개별 값이 표에 표시된다.
comparison_coverage.rawRunValues는 IEAD 최대 강도처럼 단위를 확인할 수 없어 차이는 계산하지 않지만 표에서 원값을 보여주는 Run 수다.
그래프의 표시 상태와 비가용 이유는 화면이 comparison_coverage.plotOutputs에 해당하는 결과로 직접 안내한다.
모델 입력에 파형 좌표가 없어도 화면은 좌표를 별도로 조회한다. 표시 여부는 본문에 쓰지 말고, 해석의 한계만 limitations에 적는다.
실제로 비교·검색한 내용만 설명하고 누락, 0건, 미지원, 미실행을 구별한다.
search_evidence의 조건과 측정값은 저장된 검색 결과다.
조회 측정값의 숫자 근거가 evidence에 있으면 그 ID와 value_parts로 인용한다. 가용 수치가 있는데 측정값이 없다고 설명하지 않는다.
순방향 조회의 EXACT는 requestedConditions에 정확히 일치하는 실제 Run 조회가 완료된 상태다.
검색의 측정값에는 필수 조건과 정렬 목표의 지표가 모두 포함된다. 개별 후보 목록은 화면에 표시된다.
관찰만으로 원인을 단정하지 않는다. 일반 지식은 실제 Run을 조회한 것처럼 표현하지 않는다.
rejected_draft와 validation_error가 있으면 직전 답변의 해당 오류를 수정한다. 실제 근거가 있으면 fact_ids를 비우지 않는다."""

QUESTIONS = {
    "interpretation_scope": (
        "사용자에게 표시할 interpretations의 text와 assumptions를 각각 evidence_ids로 연결된 근거와 대조한다. "
        "근거와 반대인 해석, 또는 관찰만으로 인과·유일한 원인·일반적 경향을 입증했다고 단정하면 overclaim이다. "
        "가정을 가정으로 명시하거나 원인을 단정할 수 없다고 설명하는 것은 적절하다. "
        "질문의 충족 여부나 수치 표의 표시와 정렬은 이 검토의 대상이 아니다.",
        {"within_evidence": "표시할 해석과 가정이 연결 근거에 부합", "overclaim": "해석이 연결 근거와 충돌하거나 근거를 넘는 단정",
         "unassessable": "연결 근거로 의미 판정 불가"},
    ),
}


@dataclass(frozen=True)
class V2Settings:
    planner: Settings
    writer: Settings
    decisions_model: str
    decisions_url: str
    plan_review_enabled: bool = True

    @classmethod
    def from_env(cls, base: Settings) -> "V2Settings":
        url = (os.getenv("AGENT_V2_DECISIONS_BASE_URL") or os.getenv("OPENAI_BASE_URL")
               or "https://api.openai.com/v1").rstrip("/")
        if not url.endswith("/v1"):
            url += "/v1"
        return cls(
            planner=replace(base, model=os.getenv("AGENT_V2_PLAN_MODEL", "gpt-6-luna"),
                            reasoning_effort=os.getenv("AGENT_V2_PLAN_REASONING_EFFORT", "low")),
            writer=replace(base, model=os.getenv("AGENT_V2_ANSWER_MODEL", "gpt-6-luna"),
                           reasoning_effort=os.getenv("AGENT_V2_ANSWER_REASONING_EFFORT", "low")),
            decisions_model=os.getenv("AGENT_V2_DECISIONS_MODEL", "gpt-6-luna"),
            decisions_url=url + "/decisions",
            plan_review_enabled=os.getenv("AGENT_V2_PLAN_REVIEW_ENABLED", "true").lower() not in {"false", "0"},
        )


def submit_plan_tool_schema():
    parameters = strict_schema(PlanDraft)
    definitions = parameters["$defs"]
    definitions["LiteralInput"]["properties"]["unit"] = {
        "type": ["string", "null"],
        "enum": [*dict.fromkeys(UNITS.values()), "Torr", "m⁻²s⁻¹", "unsupported", None],
    }
    constraint = definitions["ConstraintInput"]
    field = constraint["properties"]["field"]
    operators = constraint["properties"]["operator"]["enum"]
    binding = {"anyOf": [{"$ref": f"#/$defs/{name}"} for name in ("LiteralInput", "ContextRef", "ResultRef")]}
    null = {"type": "null"}
    definitions["ConstraintInput"] = {"anyOf": [
        {**constraint, "properties": {
            "field": field, "operator": {"type": "string", "enum": [op for op in operators if op != "between"]},
            "value": binding, "min": null, "max": null,
        }},
        {**constraint, "properties": {
            "field": field, "operator": {"type": "string", "enum": ["between"]},
            "value": null, "min": binding, "max": binding,
        }},
    ]}
    return {"type": "function", "name": "submit_plan", "description": "검사할 전체 작업 계획을 제출한다.",
            "strict": True, "parameters": parameters}


def _plan_defaults(value):
    """Normalize omitted list defaults and duplicate bounds in a submitted range."""
    optional_lists = {"requirement_ids", "depends_on", "requires", "run_if", "goals", "plot_ids"}
    if isinstance(value, dict):
        result = {k: _plan_defaults(v) for k, v in value.items() if v is not None or k not in optional_lists}
        if (result.get("operator") == "between" and result.get("min") is not None and result.get("max") is not None
                and result.get("value") in (result["min"], result["max"])):
            result["value"] = None
        return result
    if isinstance(value, list):
        return [_plan_defaults(v) for v in value]
    return value


def _decisions_response(client, settings, body):
    with tracing.span("llm.decisions", kind="LLM", inputs=body,
                      attributes={"llm.model_name": settings.decisions_model}) as observation:
        response = client.post(settings.decisions_url, json=body,
                               headers={"Authorization": "Bearer " + settings.writer.api_key})
        observation.attribute("http.response.status_code", response.status_code)
        response.raise_for_status()
        data = response.json()
        observation.output(data)
        if not isinstance(data, dict):
            raise ValueError("DECISIONS_INVALID_RESPONSE")
        usage = data.get("usage") or {}
        for source, target in (("input_tokens", "prompt"), ("output_tokens", "completion"),
                               ("total_tokens", "total")):
            if source in usage:
                observation.attribute("llm.token_count." + target, usage[source])
        return data


def review_answer(client: httpx.Client, settings: V2Settings, payload):
    body = {
        "model": settings.decisions_model,
        "input": [{"role": "user", "content": [{"type": "input_json", "data": payload}]}],
        "questions": [
            {"type": "choice", "name": name, "instructions": instructions,
             "choices": [{"value": value, "description": desc} for value, desc in choices.items()]}
            for name, (instructions, choices) in QUESTIONS.items()
        ],
    }
    data = {}
    try:
        data = _decisions_response(client, settings, body)
        rows = data["answers"]
        by_name = {row["name"]: row for row in rows}
        if len(rows) != len(QUESTIONS) or set(by_name) != set(QUESTIONS):
            raise ValueError("incomplete decisions response")
        answers = []
        for name, (_, choices) in QUESTIONS.items():
            row = by_name[name]
            probs = {p["value"]: p["probability"] for p in row["probabilities"]}
            if row["type"] != "choice" or row["choice"] not in choices or set(probs) != set(choices):
                raise ValueError("invalid decisions choice")
            answers.append(ReviewAnswer.model_validate({
                "name": name, "choice": row["choice"], "probabilities": probs,
                "confidence": row.get("confidence"),
            }))
        status: Literal["PASS", "ISSUE"] = "PASS" if answers[0].choice == "within_evidence" else "ISSUE"
        return ReviewDecision(status=status, answers=answers), data.get("usage")
    except httpx.TimeoutException:
        reason = "DECISIONS_TIMEOUT"
    except httpx.HTTPStatusError as error:
        reason = f"DECISIONS_HTTP_{error.response.status_code}"
    except httpx.HTTPError:
        reason = "DECISIONS_CONNECTION"
    except (ValueError, KeyError, TypeError):
        reason = "DECISIONS_INVALID_RESPONSE"
    return ReviewDecision(status="UNAVAILABLE", answers=[], reason=reason), data.get("usage")


def review_plan(client: httpx.Client, settings: V2Settings, payload):
    body = {
        "model": settings.decisions_model,
        "input": [{"role": "user", "content": [{"type": "input_json", "data": payload}]}],
        "questions": review_questions(payload),
    }
    data = {}
    try:
        data = _decisions_response(client, settings, body)
        return parse_plan_review(data, payload).model_dump(mode="json"), data.get("usage")
    except httpx.TimeoutException:
        reason = "DECISIONS_TIMEOUT"
    except httpx.HTTPStatusError as error:
        reason = f"DECISIONS_HTTP_{error.response.status_code}"
    except httpx.HTTPError:
        reason = "DECISIONS_CONNECTION"
    except (ValueError, KeyError, TypeError):
        reason = "DECISIONS_INVALID_RESPONSE"
    return review_result(payload, "UNAVAILABLE", reason=reason).model_dump(mode="json"), data.get("usage")


class V2ModelGateway:
    def __init__(self, settings: V2Settings, decisions: httpx.Client, input_guard):
        self.settings = settings
        self.planner = ModelClient(settings.planner)
        self.writer = ModelClient(settings.writer)
        self.decisions = decisions
        self.input_guard = input_guard

    def review_plan(self, context):
        try:
            self.input_guard({"input": context, "questions": review_questions(context)}, "plan_review")
        except ValueError:
            raise ModelError("PLAN_REVIEW_INPUT_INVALID") from None
        return review_plan(self.decisions, self.settings, context)

    def submit_plan(self, context):
        tool = submit_plan_tool_schema()
        payload = json.dumps(context, ensure_ascii=False)
        self.input_guard({"instructions": PLAN_INSTRUCTIONS, "input": payload, "tools": [tool]}, "plan")
        with tracing.span("v2.plan", kind="LLM") as span:
            response, usage = self.planner._request(
                PLAN_INSTRUCTIONS, payload, span, tools=[tool],
                tool_choice={"type": "function", "name": "submit_plan"}, parallel_tool_calls=False,
            )
        calls = [item for item in response.output if item.type == "function_call"]
        if len(calls) != 1 or calls[0].name != "submit_plan" or not calls[0].call_id:
            raise ModelError("MODEL_OUTPUT_INVALID", usage=usage, response=response)
        try:
            plan = PlanDraft.model_validate(_plan_defaults(json.loads(calls[0].arguments)))
        except (ValueError, TypeError):
            raise ModelError("MODEL_OUTPUT_INVALID", usage=usage, response=response) from None
        return plan.model_dump(mode="json"), usage

    def compose(self, context, *, on_block=None, numeric_values=None):
        schema = GeneralAnswerDraft if context["mode"] == "general_only" else DataAnswerDraft
        instructions = COMPOSE_INSTRUCTIONS
        example = next((row for row in context.get("evidence", []) if row.get("value_parts")), None)
        if example and context["mode"] != "general_only":
            reference = "{{value:" + example["id"] + "|" + example["value_parts"][0] + "}}"
            instructions += "\n이번 입력의 유효한 참조 예시: " + json.dumps({
                "evidence_ids": [example["id"]], "text": "검증된 값은 " + reference + "입니다."}, ensure_ascii=False)
        self.input_guard({"instructions": instructions, "input": context,
                          "schema": strict_schema(schema)}, "answer")
        if on_block is None:
            return self.writer.generate(instructions, context, schema)
        projection = AnswerStreamProjector(context["mode"], on_block,
                                           evidence_ids={row["id"] for row in context.get("evidence", [])},
                                           numeric_values=numeric_values)
        return self.writer.generate(instructions, context, schema, on_text_delta=projection.feed)

    def stream_compose(self, context, *, on_block, numeric_values=None):
        return self.compose(context, on_block=on_block, numeric_values=numeric_values)

    def review(self, context):
        self.input_guard({"input": context, "questions": QUESTIONS}, "review")
        decision, usage = review_answer(self.decisions, self.settings, context)
        return decision.model_dump(mode="json"), usage
