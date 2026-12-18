"""Test first-plan provenance and separation from eventual recovery."""

from copy import deepcopy
from types import SimpleNamespace

import pytest

from .automatic_improvement import SPLIT_COUNTS, first_plan_grade, grade_plan, summarize, verify_graph_review


def test_automatic_improvement_baseline_and_holdout_distribution():
    assert SPLIT_COUNTS == {"learning": {1: 10, 2: 20, 3: 35, 4: 35},
                            "evaluation": {1: 5, 2: 10, 3: 17, 4: 18}}


def reference_case(question, steps, selected=(), *, general=False):
    quote = {"message_key": "question", "quote": question}
    plan = {
        "schema_version": 2,
        "request_mode": "general_only" if general else "data_request",
        "base_revision": None,
        "requirements": [{"id": "req", "text": question, "sources": [quote],
                          "handled_by": [step["id"] for step in steps]}],
        "steps": [{**step, "requirement_ids": ["req"]} for step in steps],
    }
    return {"question": question, "selected": list(selected), "referencePlan": plan, "expected": {"general": general}}


def literal(value, unit, quote):
    return {"kind": "literal", "value": value, "unit": unit,
            "source": {"message_key": "question", "quote": quote}}


def ref(step_id, field, kind="scalar", **scope):
    return {"kind": "result_ref", "step_id": step_id, "field": field, "scope": {"kind": kind, **scope}}


def search(step_id, metric, operator, value, *, dependencies=()):
    return {"id": step_id, "kind": "tool", "tool": "reverse_search", "depends_on": list(dependencies),
            "inputs": {"constraints": [{"field": metric, "operator": operator, "value": value}]}}


def compare(step_id, source, fields, *, dependencies=()):
    return {"id": step_id, "kind": "tool", "tool": "compare_runs", "depends_on": list(dependencies),
            "inputs": {"runs": source, "fields": fields}}


@pytest.fixture
def whole_group():
    return reference_case("압력 8 mTorr 이상인 후보 전체의 플럭스를 비교해줘.", [
        search("find", "pressure", "gte", literal(8, "mTorr", "8 mTorr 이상")),
        compare("compare", ref("find", "candidates", "candidate_group"), ["ionFlux"], dependencies=("find",)),
    ], ("ART-A", "ART-B"))


def test_good_plan_ids_and_independent_order_can_change():
    case = reference_case("압력 8 mTorr와 10 mTorr의 후보를 따로 찾아줘.", [
        search("low", "pressure", "eq", literal(8, "mTorr", "8 mTorr")),
        search("high", "pressure", "eq", literal(10, "mTorr", "10 mTorr")),
    ])
    candidate = deepcopy(case["referencePlan"])
    candidate["requirements"][0]["handled_by"] = ["x1", "x2"]
    for new_id, step in zip(["x1", "x2"], candidate["steps"], strict=True):
        step["id"] = new_id
    candidate["steps"].reverse()
    assert grade_plan(case, candidate)["pass"]


def test_same_tools_wrong_comparison_source_is_a_first_plan_failure(whole_group):
    candidate = deepcopy(whole_group["referencePlan"])
    candidate["steps"][1]["inputs"]["runs"] = {"kind": "context_ref", "key": "selected_runs"}
    grade = grade_plan(whole_group, candidate)
    assert not grade["pass"]
    assert {item["check"] for item in grade["failures"]} == {"runs"}


def test_exact_total_candidate_gate_is_rejected(whole_group):
    candidate = deepcopy(whole_group["referencePlan"])
    candidate["steps"][1]["requires"] = [{"step_id": "find", "field": "candidates", "count": 2}]
    grade = grade_plan(whole_group, candidate)
    assert not grade["pass"]
    assert [failure["check"] for failure in grade["failures"]] == ["unexpected_execution_gate"]


def test_literal_number_does_not_satisfy_calculated_threshold():
    case = reference_case("선택한 두 Run의 플럭스 평균보다 높은 후보를 찾아줘.", [
        compare("read", {"kind": "context_ref", "key": "selected_runs"}, ["ionFlux"]),
        {"id": "mean", "kind": "derive", "operation": "mean", "depends_on": ["read"],
         "inputs": {"values": ref("read", "ionFlux", "context_selection", key="selected_runs")}},
        search("find", "ionFlux", "gt", ref("mean", "value"), dependencies=("mean",)),
    ], ("ART-A", "ART-B"))
    candidate = deepcopy(case["referencePlan"])
    candidate["steps"][-1]["inputs"]["constraints"][0]["value"] = literal(
        120, "10¹⁸ m⁻²s⁻¹", case["question"])
    grade = grade_plan(case, candidate)
    assert not grade["pass"]
    assert "referencedFilters" in [entry["check"] for entry in grade["failures"]]


def test_replans_and_final_completion_do_not_change_first_plan_score(whole_group):
    candidate = deepcopy(whole_group["referencePlan"])
    candidate["steps"][1]["inputs"]["runs"] = {"kind": "context_ref", "key": "selected_runs"}
    attempts = [
        {"id": "first", "kind": "PLAN_INITIAL", "outcome": {"data": candidate}},
        {"id": "repair", "kind": "REPLAN", "outcome": {"data": whole_group["referencePlan"]}},
    ]
    grade = first_plan_grade(whole_group, attempts)
    stats = summarize([{
        "steps": 2,
        "firstPlan": grade,
        "grade": {"pass": True, "answerReviewRequired": False},
        "recovery": {"decisionsReplanRecovered": True, "category": "passed_after_decisions_replan",
                     "decisionsCaughtIssue": True},
    }])
    assert grade["attemptId"] == "first"
    assert stats["firstPlanPass"] == 0
    assert stats["finalDeterministicPass"] == stats["wrongFirstPlanThenDecisionsReplanPass"] == 1


def test_review_enabled_in_actual_graph_checkpoint():
    case = reference_case("이온 플럭스의 정의를 설명해줘.", [
        {"id": "explain", "kind": "tool", "tool": "explain_answer", "inputs": {"mode": "concept"}},
    ], general=True)
    assert verify_graph_review(SimpleNamespace(plan_review_enabled=True), [case])
    with pytest.raises(ValueError, match="disabled"):
        verify_graph_review(SimpleNamespace(plan_review_enabled=False), [case])


@pytest.mark.parametrize("confirmation", ["baseline", "trend_axis", "run_selection"])
def test_only_comparison_options_normalize_candidate_binding(confirmation):
    selected = {"kind": "context_ref", "key": "selected_runs"}
    selection = confirmation == "run_selection"
    wait = {"id": "wait", "kind": "await_input", "confirmation": confirmation,
            "inputs": {"target_step_id": "compare", "field": "runs" if selection else confirmation}}
    case = reference_case("선택한 후보를 비교해줘", [
        wait, compare("compare", ref("wait", "selection") if selection else selected, ["ionFlux"],
                      dependencies=("wait",))], ("ART-A", "ART-B"))
    candidate = deepcopy(case["referencePlan"])
    candidate["steps"][0]["inputs"]["candidates"] = selected
    assert grade_plan(case, case["referencePlan"])["pass"]
    grade = grade_plan(case, candidate)
    assert grade["pass"] == (not selection)
    if selection:
        assert grade["failures"][0]["check"] == "candidates"


def test_offline_reference_replay():
    from .verify_reference_plans import replay

    case = reference_case("이온 플럭스의 정의를 설명해줘.", [
        {"id": "explain", "kind": "tool", "tool": "explain_answer", "inputs": {"mode": "concept"}},
    ], general=True)
    case.update(id="L101", baseline=None, hitl=[])
    case["expected"].update(searches=[], comparisons=[])
    result = replay(case, {"runs": [], "byId": {}})
    assert result["executionStatus"] == "COMPLETE"


def test_isolated_launcher_requires_explicit_live_and_checks_review(monkeypatch, tmp_path):
    from . import isolated_improvement as launcher

    calls = []
    monkeypatch.setattr(launcher.subprocess, "run", lambda cmd, **kwargs: calls.append(cmd))
    monkeypatch.setattr(launcher.os, "umask", lambda _: None)
    argv = ["launcher", "--dataset", str(tmp_path / "dataset"), "--bundle", str(tmp_path / "bundle"),
            "--output", str(tmp_path / "output")]
    monkeypatch.setattr("sys.argv", argv)
    launcher.main()
    assert len(calls) == 1 and "--live" not in calls[0] and "--connection" not in calls[0]
    snapshot = tmp_path / "snapshot"
    (snapshot / "storage").mkdir(parents=True)
    (snapshot / "source.dump").touch()
    argv.extend(["--live", "--snapshot", str(snapshot), "--env-file", str(tmp_path / "eval.env"),
                 "--dashboard-baseline", str(tmp_path / "baseline"), "--proposal", str(tmp_path / "proposal"),
                 "--max-followups", "0", "--no-publish"])
    monkeypatch.setattr(launcher.flow_grader, "configure", lambda _: None)
    monkeypatch.setattr(launcher.flow_grader, "load_oracle", lambda: {})
    monkeypatch.setattr(launcher.automatic_improvement, "load_sets", lambda *_: {"learning": []})
    model = SimpleNamespace(model="gpt-6-luna", reasoning_effort="low")
    settings = SimpleNamespace(planner=model, writer=model, decisions_model=model.model, plan_review_enabled=False)
    monkeypatch.setattr(launcher, "live_configuration", lambda *_: (None, settings))
    monkeypatch.setattr(launcher, "run_in_isolated_backend", lambda logs, snap, cmd: calls.append(cmd))
    with pytest.raises(ValueError, match="disabled"):
        launcher.main()
    assert len(calls) == 1
    settings.plan_review_enabled = True
    monkeypatch.setattr(launcher.automatic_improvement, "verify_graph_review", lambda *_: True)
    launcher.main()
    assert len(calls) == 2
    assert calls[1][-3:] == ["--max-followups", "0", "--no-publish"]
