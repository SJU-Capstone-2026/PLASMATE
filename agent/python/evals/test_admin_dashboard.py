import json
from shutil import copytree
from types import SimpleNamespace

import pytest

from . import dashboard_data, validate_plan_proposal


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))


@pytest.fixture
def baseline(tmp_path):
    path = tmp_path / "baseline"
    trial = path / "trials" / "L101-1"
    write(path / "manifest.json", {"startedAt": "2026-11-27T16:43:00+00:00", "settings": {"planner": "test"}})
    write(path / "summary.json", {"automaticImprovement": {"trials": 1, "firstPlanPass": 1,
                                                          "finalDeterministicPass": 1}})
    write(path / "matrix.json", [{"case": "L101", "trial": 1, "mode": "api"}])
    write(trial / "execution-records.json", {
        "plans": [{"revision": 1, "plan": {"steps": [{"id": "same", "tool": "reverse_search", "kind": "tool"}]}},
                  {"revision": 2, "plan": {"steps": [{"id": "same", "tool": "compare_runs", "kind": "tool"}]}}],
        "steps": [{"id": "t1", "plan_revision": 1, "step_id": "same", "result": {"status": "empty"}},
                  {"id": "t2", "plan_revision": 2, "step_id": "same", "result": {"status": "partial"}},
                  {"id": "t3", "plan_revision": 2, "step_id": "same", "result": None}],
        "models": [{"kind": "PLAN_INITIAL", "outcome": {"usage": {"inputTokens": 10, "outputTokens": 3}}},
                   {"kind": "PLAN_REVIEW", "outcome": {"usage": {"input_tokens": 4, "output_tokens": 2}}},
                   {"kind": "PLAN_REVIEW", "outcome": {"error": "test"}}],
    })
    return path


def test_old_logs_show_call_counts_and_unknown_timing(baseline):
    arm = dashboard_data.read_arm(baseline)
    tools = arm["tools"]
    assert tools["reverse_search"]["successes"] == 1
    assert tools["compare_runs"]["calls"] == 2
    assert tools["compare_runs"]["partial"] == 1
    assert tools["compare_runs"]["unknown"] == 1
    assert tools["compare_runs"]["timed"] == 0
    assert arm["models"]["PLAN_REVIEW"] == {"calls": 2, "measured": 1, "input": 4, "output": 2}
    (baseline / "step-timings.jsonl").write_text('{"id":"t2","milliseconds":8}\n{"id":"t2","milliseconds":8}\n')
    measured = dashboard_data.read_arm(baseline)["tools"]["compare_runs"]
    assert measured["timed"] == 1 and measured["milliseconds"] == 8


def test_comparison_round_tracks_the_evaluation_used(baseline, tmp_path):
    registry = dashboard_data.registry_for(baseline)
    manifest = dashboard_data.read_json(baseline / "manifest.json")
    manifest["planInstructionsSha256"] = "accepted-prompt"
    write(baseline / "manifest.json", manifest)
    accepted = dashboard_data.read_arm(baseline)
    newer = {**accepted, "startedAt": "2026-11-28T00:00:00+00:00"}
    for round_number, arm in ((1, accepted), (2, newer)):
        run_id = str(round_number) * 32
        write(registry / f"{run_id}.json", {
            "id": run_id, "round": round_number, "status": "eligible",
            "finishedAt": arm["startedAt"], "candidateSha256": "accepted-prompt",
            "arms": {"learning-candidate": arm, "evaluation-candidate": arm},
        })

    legacy_id = "3" * 32
    write(registry / f"{legacy_id}.json", {
        "id": legacy_id, "round": 3, "status": "below_threshold",
        "finishedAt": newer["startedAt"], "arms": {"evaluation-original": accepted},
    })
    assert dashboard_data.run_details(registry, legacy_id)["baselineRound"] == 1

    args = SimpleNamespace(baseline=baseline, proposal=tmp_path / "proposal", output=tmp_path / "arms")
    result = {"status": "below_threshold", "splits": {"learning": {
        "trials": 1, "basePass": 1, "candidatePass": 0, "passed": False,
    }}}
    saved = dashboard_data.save_completion(args, result)
    assert saved["baselineRound"] == 1
    assert dashboard_data.run_details(registry, saved["id"])["baselineRound"] == 1


def test_new_pipeline_advances_only_after_validation_and_retries_keep_their_baseline(
    baseline, tmp_path, monkeypatch,
):
    book = validate_plan_proposal.read_rulebook()
    prompt_hash = validate_plan_proposal.digest(book.render().encode())
    seen = []

    def start(name, *, explicit=None):
        return validate_plan_proposal.run_pipeline(SimpleNamespace(
            baseline=explicit, dashboard_baseline=baseline, output=tmp_path / name,
            proposal=tmp_path / (name + "-proposal"), repo="example/agent", publish=False, max_followups=0,
        ))[0]

    def evaluate(args):
        seen.append(args)
        passed = args.output.name in {"approved", "next-approved"}
        if passed:
            args.proposal.mkdir()
            (args.proposal / "candidate.md").write_text(book.markdown)
            for split in ("learning", "evaluation"):
                arm = args.output / (split + "-candidate")
                copytree(baseline, arm)
                manifest = dashboard_data.read_json(arm / "manifest.json")
                manifest.update(split=split, planInstructionsSha256=prompt_hash,
                                workerPlanInstructionsSha256=prompt_hash,
                                graphPlanReviewEnabled=True)
                manifest["settings"]["planReviewEnabled"] = True
                write(arm / "manifest.json", manifest)
        return {"status": "eligible" if passed else "below_threshold", "failedSplit": None if passed else "learning",
                "candidateSha256": prompt_hash, "pullRequest": "https://github.com/example/agent/pull/4" if passed else None,
                "splits": {split: {"trials": 1, "basePass": 0, "candidatePass": int(passed), "passed": passed}
                           for split in (("learning", "evaluation") if passed else ("learning",))}}

    monkeypatch.setattr(validate_plan_proposal, "validate", evaluate)
    approved = start("approved", explicit=baseline)
    registry = dashboard_data.registry_for(baseline)
    entries = dashboard_data.list_runs(registry)
    assert entries[0]["round"] == approved["round"]
    assert "_candidateArtifacts" not in dashboard_data.run_details(registry, entries[0]["id"])
    start("miss")
    assert seen[-1].baseline == tmp_path / "approved/learning-candidate"
    assert seen[-1].evaluation_baseline == tmp_path / "approved/evaluation-candidate"
    assert seen[-1].baseline_rulebook == tmp_path / "approved-proposal/candidate.md"
    assert seen[-1].parent_pr == 4

    start("next-approved")
    assert seen[-1].baseline == tmp_path / "approved/learning-candidate"
    start("after-pass")
    assert seen[-1].baseline == tmp_path / "next-approved/learning-candidate"
    start("miss")
    assert seen[-1].baseline == tmp_path / "approved/learning-candidate"


@pytest.mark.parametrize("structured", [False, True])
def test_completion_records_editor_input_and_updates_same_run(baseline, tmp_path, monkeypatch, structured):
    args = SimpleNamespace(baseline=baseline, proposal=tmp_path / "proposal", output=tmp_path / "arms",
                           evaluate=False, generate_if_missing=False, publish=True)
    if structured:
        instructions = {"rules": {"plan.rule": {"section": "topic", "text": "before"}}}
        target = {"rule_id": "plan.rule"}
    else:
        instructions = {"sections": {"topic": "before"}}
        target = {"section": "topic", "before": "before"}
    write(args.proposal / "input.json", {**instructions, "failures": [], "successes": []})
    (args.proposal / "editor-instructions.txt").write_text("editor system prompt")
    write(args.proposal / "response.json", {"data": {"action": "replace", "reason": "why", "after": "after", **target},
                                          "usage": {"inputTokens": 8, "outputTokens": 4}})
    monkeypatch.setattr(validate_plan_proposal, "validate", lambda _: {"status": "below_threshold", "splits": {}})
    validate_plan_proposal.run_and_record(args)
    registry = dashboard_data.registry_for(baseline)
    entries = dashboard_data.list_runs(registry)
    assert len(entries) == 1 and "editor" not in entries[0]
    details = dashboard_data.run_details(registry, entries[0]["id"])
    assert details["editor"]["reason"] == "why"
    assert details["editor"]["after"] == "after"
    assert details["editor"]["section"] == "topic" and details["editor"]["before"] == "before"
    assert details["editor"]["rule_id"] == target.get("rule_id")
    assert all(details["editor"]["input"][k] == v for k, v in instructions.items())
    assert details["editor"]["instructions"] == "editor system prompt"
    assert details["editor"]["tokens"]["output"] == 4
    validate_plan_proposal.run_and_record(args)
    assert len(dashboard_data.list_runs(registry)) == 1


def test_eligible_round_publishes_once_and_preserves_result_on_api_error(baseline, tmp_path, monkeypatch):
    import httpx

    args = SimpleNamespace(baseline=baseline, proposal=tmp_path / "proposal", output=tmp_path / "arms", publish=True)
    monkeypatch.setattr(validate_plan_proposal, "validate", lambda _: {"status": "eligible", "splits": {}})
    calls = []

    def publish(_args, result):
        calls.append(result["round"])
        if len(calls) == 1:
            httpx.Response(403, request=httpx.Request("POST", "https://api.github.com/")).raise_for_status()
        return "https://github.com/org/repo/pull/1"

    monkeypatch.setattr(validate_plan_proposal, "publish_validated", publish)
    with pytest.raises(httpx.HTTPStatusError):
        validate_plan_proposal.run_and_record(args)
    registry = dashboard_data.registry_for(baseline)
    run = dashboard_data.list_runs(registry)[0]
    assert run["status"] == "eligible" and run["round"] == 1
    assert dashboard_data.run_details(registry, run["id"])["publicationError"] == "GitHub HTTP 403"
    assert validate_plan_proposal.run_and_record(args)["pullRequest"].endswith("/1")
    assert validate_plan_proposal.run_and_record(args)["pullRequest"].endswith("/1")
    assert calls == [1, 1]
    other = SimpleNamespace(baseline=tmp_path / "older" / "candidate", dashboard_baseline=baseline,
                            proposal=tmp_path / "other", output=tmp_path / "arms", publish=False)
    assert validate_plan_proposal.run_and_record(other)["round"] == 2
    assert len(dashboard_data.list_runs(registry)) == 2
    assert calls == [1, 1]


def test_failed_run_keeps_existing_records_and_does_not_record_missing_setup(baseline, tmp_path, monkeypatch):
    args = SimpleNamespace(baseline=baseline, proposal=tmp_path / "proposal", output=tmp_path / "arms",
                           evaluate=False, generate_if_missing=False)
    def fail(_):
        raise FileNotFoundError("local secret path")
    monkeypatch.setattr(validate_plan_proposal, "validate", fail)
    with pytest.raises(FileNotFoundError):
        validate_plan_proposal.run_and_record(args)
    registry = dashboard_data.registry_for(baseline)
    assert not dashboard_data.list_runs(registry)
    write(args.proposal / "input.json", {})
    with pytest.raises(FileNotFoundError):
        validate_plan_proposal.run_and_record(args)
    run = dashboard_data.list_runs(registry)[0]
    assert run["status"] == "error"
    assert "secret" not in json.dumps(run)


def test_l102_repeat_attaches_to_verified_candidate_without_replacing_round(baseline, tmp_path):
    args = SimpleNamespace(baseline=baseline, proposal=tmp_path / "proposal", output=tmp_path / "arms")
    step_counts = {"1": {"trials": 10, "basePass": 10, "candidatePass": 9}}
    result = {"status": "below_threshold", "candidateSha256": "matching-candidate",
              "failedSplit": "learning", "failureReasons": [{"code": "minimum_gain", "actual": 0, "required": 1}],
              "criteria": {"learning": {"minimumGain": 1, "regression": "confirmed_regression"},
                           "evaluation": {"minimumGain": 2, "regression": "single_step_regression"}},
              "splits": {"learning": {"trials": 10, "basePass": 10, "candidatePass": 9,
                                       "passed": False, "steps": step_counts}}}
    saved = dashboard_data.save_completion(args, result)
    registry = dashboard_data.registry_for(baseline)
    diagnostic = {"case": "L102", "arms": {"round1": {"trials": 10}, "round2": {"trials": 10}}}
    with pytest.raises(ValueError, match="different candidate"):
        dashboard_data.save_diagnostic(registry, saved["id"], diagnostic, candidate_hash="wrong")
    dashboard_data.save_diagnostic(registry, saved["id"], diagnostic, candidate_hash="matching-candidate")
    refreshed = dashboard_data.save_completion(args, result)
    assert refreshed["round"] == saved["round"] and refreshed["status"] == "below_threshold"
    assert refreshed["diagnostics"] == {"L102": diagnostic}
    assert dashboard_data.list_runs(registry)[0]["failedSplit"] == "learning"
    details = dashboard_data.run_details(registry, saved["id"])
    assert details["failureReasons"] == result["failureReasons"]
    assert details["criteria"] == result["criteria"]
    assert details["splits"]["learning"]["steps"] == step_counts


def test_local_http_routes_open_without_login_and_guard_host(baseline, tmp_path):
    from .admin_dashboard import handler_for

    handler = handler_for(dashboard_data.read_arm(baseline), tmp_path / "private")
    request = handler.__new__(handler)
    request.server = SimpleNamespace(server_port=8786)
    replies = []
    request.respond = lambda *args, **kwargs: replies.append((args, kwargs))
    request.path = "/api/baseline"
    request.headers = {"Host": "127.0.0.1:8786"}
    request.do_GET()
    reply, _ = replies.pop()
    assert reply[0] == 200 and json.loads(reply[1])["score"]["trials"] == 1
    request.path = "/"
    request.do_GET()
    reply, _ = replies.pop()
    assert reply[0] == 200 and "자동개선 대시보드" in reply[1].decode()
    request.path = "/api/runs/../../baseline"
    request.do_GET()
    assert replies.pop()[0] == (404,)
    request.headers["Host"] = "external.test:8786"
    request.path = "/api/baseline"
    request.do_GET()
    assert replies.pop()[0] == (403,)
    request.headers.update({"Host": "127.0.0.1:8786", "Sec-Fetch-Site": "cross-site"})
    request.do_GET()
    assert replies.pop()[0] == (403,)


def test_timing_wrapper_records_failed_calls_without_masking_failure(monkeypatch, tmp_path):
    from . import proposal_worker

    def calculate(*_args):
        raise ValueError("synthetic tool failure")

    times = iter((1.0, 1.125)).__next__
    monkeypatch.setattr(proposal_worker, "perf_counter", times)
    monkeypatch.setattr(proposal_worker.SequentialExecutor, "_calculate", calculate)
    ledger = tmp_path / "step-timings.jsonl"
    executor = proposal_worker.timed_executor(ledger)(SimpleNamespace(progress=None))
    with pytest.raises(ValueError, match="synthetic tool failure"):
        executor._calculate("test-execution", {}, {}, [])
    assert json.loads(ledger.read_text()) == {"id": "test-execution", "milliseconds": 125.0}
