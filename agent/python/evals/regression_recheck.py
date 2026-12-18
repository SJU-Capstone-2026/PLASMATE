"""Confirm first-plan regressions from three fresh requests per prompt."""

from collections import Counter
import json

from .automatic_improvement import first_plan_grade
from .dashboard_data import read_json
from .plan_proposal import editor_example, verify_attempt_prompt


def confirmed_errors(baseline, candidate):
    if len(baseline) != 3 or len(candidate) != 3 or not all(row["pass"] for row in baseline):
        return []
    errors = Counter()
    for row in candidate:
        if not row.get("modelError"):
            errors.update({json.dumps(failure, sort_keys=True, ensure_ascii=False) for failure in row["failures"]
                           if failure["check"] not in {"plan_missing", "initial_attempt_count"}})
    repeated = []
    for error, count in sorted(errors.items()):
        if count >= 2:
            failure = json.loads(error)
            repeated.append({**failure, "trials": count})
    return repeated


def read_arm(directory, cases, prompt_hash):
    matrix = read_json(directory / "matrix.json")
    expected = {(case_id, trial, "api") for case_id in cases for trial in (1, 2, 3)}
    if len(matrix) != len(expected) or {(r["case"], r["trial"], r["mode"]) for r in matrix} != expected:
        raise ValueError("Repeat comparison matrix does not match the selected cases")
    rows = {case_id: [] for case_id in cases}
    requests = []
    for case_id, trial, _ in sorted(expected):
        path = directory / "trials" / f"{case_id}-{trial}"
        result = read_json(path / "result.json")
        records = read_json(path / "execution-records.json")
        verify_attempt_prompt(records["models"], prompt_hash)
        first = first_plan_grade(cases[case_id], records["models"])
        if ((result["case"], result["trial"], result["mode"], result["evaluationMode"])
                != (case_id, trial, "api", "real_model")
                or result["view"]["question"] != cases[case_id]["question"]
                or any(attempt["request_id"] != result["requestId"] for attempt in records["models"])):
            raise ValueError("Repeat comparison result does not belong to this request")
        initial = next(row for row in records["models"] if row["kind"] == "PLAN_INITIAL")
        rows[case_id].append({**first, "plan": initial["outcome"].get("data")})
        requests.append(result["requestId"])
    return rows, requests


def summarize(cases, baseline, candidate):
    baseline_path, baseline_hash = baseline
    candidate_path, candidate_hash = candidate
    baseline_rows, baseline_ids = read_arm(baseline_path, cases, baseline_hash)
    candidate_rows, candidate_ids = read_arm(candidate_path, cases, candidate_hash)
    if len(set(baseline_ids + candidate_ids)) != 6 * len(cases):
        raise ValueError("Repeat comparison contains duplicate requests")
    reports = []
    for case_id, case in sorted(cases.items()):
        base_trials, candidate_trials = baseline_rows[case_id], candidate_rows[case_id]
        repeated = confirmed_errors(base_trials, candidate_trials)
        report = {"case": case_id, "steps": case["steps"], "trialsPerArm": 3,
                  "basePass": sum(row["pass"] for row in base_trials),
                  "candidatePass": sum(row["pass"] for row in candidate_trials), "repeatedErrors": repeated}
        if repeated:
            first_error = {key: value for key, value in repeated[0].items() if key != "trials"}
            wrong = next(row for row in candidate_trials if not row["modelError"] and any(
                first_error == json.loads(json.dumps(failure)) for failure in row["failures"]))
            report["example"] = {**editor_example(case, wrong["plan"]), "differences": wrong["failures"]}
        reports.append(report)
    return reports
