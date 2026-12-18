"""Replay authored reference plans through the V2 graph without model calls."""

import argparse
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

from evals import automatic_improvement, flow_grader
from evals.v2_harness import EvaluationJournal
from kplasma_agent.domain.common import run_ref
from kplasma_agent.graphs.v2 import build_v2_graph
from kplasma_agent.v2.plan_checks import choices_for
from kplasma_agent.v2.plan_review import review_result
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command


class ScriptedGateway:
    settings = SimpleNamespace(plan_review_enabled=True)

    def __init__(self, case):
        self.case = case

    def submit_plan(self, payload):
        assert payload["base_revision"] is None
        return self.case["referencePlan"], None

    def review_plan(self, payload):
        checks = [
            {"name": spec["name"], "kind": spec["kind"], "choice": "match", "confidence": 1.0,
             "probabilities": {choice: float(choice == "match") for choice in choices_for(spec["kind"])}}
            for spec in payload["check_specs"]
        ]
        return review_result(payload, "PASS", checks=checks).model_dump(mode="json"), None

    def compose(self, payload):
        text = "기준 계획을 오프라인에서 재생하는 테스트 응답입니다. 실제 모델의 답변 품질 평가에는 사용하지 않습니다."
        if payload["mode"] == "general_only":
            return {"paragraphs": [text], "sources": []}, None
        evidence_id = payload["evidence"][0]["id"]
        return {"fact_ids": [evidence_id], "interpretations": [],
                "limitations": [{"id": "local-check", "evidence_ids": [evidence_id], "text": text}]}, None


def context(oracle, run_ids, baseline=None):
    return {
        "entries": [{"key": f"R{i}", "ref": run_ref(oracle["byId"][rid]), "origin": {"kind": "run_tag"}}
                    for i, rid in enumerate(run_ids, 1)],
        "baselineKey": f"R{run_ids.index(baseline) + 1}" if baseline else None,
    }


def replay(case, oracle):
    journal = EvaluationJournal(oracle["runs"])
    graph = build_v2_graph(ScriptedGateway(case), journal, InMemorySaver())
    config = {"configurable": {"thread_id": case["id"]}, "recursion_limit": 80}
    state = graph.invoke({"request_id": case["id"], "question": case["question"], "input_history": [],
                          "context": {"comparisonReference": context(oracle, case["selected"], case["baseline"])}}, config)
    for expected in case["hitl"]:
        pending = state["__interrupt__"][0].value
        assert pending["type"] == expected["type"], pending["type"]
        answer = {"type": expected["type"]}
        if expected["type"] == "run_selection":
            assert (pending["minSelections"], pending["maxSelections"]) == (expected["min"], expected["max"])
            answer["comparisonReference"] = context(oracle, expected["runIds"])
        elif "trendAxis" in expected:
            assert pending["fields"] == ["trendAxis"] and expected["trendAxis"] in pending["allowedTrendAxes"]
            answer["trendAxis"] = expected["trendAxis"]
        else:
            assert pending["fields"] == ["baselineKey"]
            option = next(item for item in pending["options"] if item["label"].endswith(" · " + expected["baselineRunId"]))
            answer.update(option["input"])
        state = graph.invoke(Command(resume=answer), config)

    assert not state.get("__interrupt__"), "unexpected additional question"
    assert state["plan_review_enabled"] is True
    assert state["plan_review"]["status"] == "PASS"
    assert state.get("replans", 0) == 0
    snapshot = state["answer"]["answerSnapshot"]
    assert snapshot["executionStatus"] == "COMPLETE", "incomplete execution"
    results = [step["outputs"].get("toolResult", {}) for step in snapshot["stepResults"]]
    actual_matches = []
    actual_comparisons = []
    for tool in results:
        if tool.get("kind") == "reverse_search":
            actual_matches.append(frozenset(ref["runId"] for ref in tool["commonRunRefs"]))
        elif tool.get("kind") == "forward_lookup":
            actual_matches.append(frozenset([tool["run"]["runId"]]))
        elif tool.get("kind") == "compare_runs":
            actual_comparisons.append(frozenset(row["ref"]["runId"] for row in tool["runs"]))
    assert Counter(actual_matches) == Counter(frozenset(item["runIds"]) for item in case["expected"]["searches"])
    assert Counter(actual_comparisons) == Counter(frozenset(item["runIds"]) for item in case["expected"]["comparisons"])
    return snapshot


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    if not __debug__:
        parser.error("Plan verification requires Python assertions")
    parser.add_argument("--bundle", type=Path, required=True)
    parser.add_argument("--dataset", type=Path, required=True)
    args = parser.parse_args()
    flow_grader.configure(args.bundle)
    oracle = flow_grader.load_oracle()
    groups = automatic_improvement.load_sets(args.dataset, oracle)
    failures = []
    for split, cases in groups.items():
        for case in cases:
            try:
                snapshot = replay(case, oracle)
                view = {"requestId": case["id"], "graphVersion": "v2", "status": "COMPLETED",
                        "answerSnapshot": snapshot}
                grade = flow_grader.grade_raw(case, view, [])
                # Replay checks graph input interrupts directly. These checks cover final data results.
                failed = [check["name"] for check in grade["checks"]
                          if not check["pass"] and not check["name"].startswith("hitl_")]
                assert not failed, failed
            except Exception as error:  # noqa: BLE001 - Collect failures across the entire test set.
                hint = str(error)[:260] if isinstance(error, AssertionError) else type(error).__name__
                failures.append((case["id"], hint))
        count = sum(cid.startswith(split[0].upper()) for cid, _ in failures)
        print(f"{split}: {len(cases) - count}/{len(cases)} reference plans")
    for case_id, hint in failures:
        print(case_id, hint)
    if failures:
        raise SystemExit(1)
