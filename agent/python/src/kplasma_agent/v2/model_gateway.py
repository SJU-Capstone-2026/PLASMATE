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
from .plan_instruction_source import PLAN_RULEBOOK
from .plan_review import parse_plan_review, review_result

PLAN_INSTRUCTIONS = PLAN_RULEBOOK.render()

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
