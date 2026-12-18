"""Synthetic proposal, worker binding, holdout gates and GitHub transport tests."""

import base64
from copy import deepcopy
import json
from types import SimpleNamespace

import httpx
import pytest

from kplasma_agent.v2.model_gateway import PLAN_INSTRUCTIONS
from kplasma_agent.v2.plan_instruction_source import PLAN_RULEBOOK, PlanRulebook

from . import proposal_worker, run_plan_proposal, validate_plan_proposal as validation
from .automatic_improvement import SPLIT_COUNTS, grade_plan
from .plan_proposal import Proposal, apply_proposal, digest, load_candidate, read_packet
from .proposal_pr import GATEWAY, RULEBOOK, RULEBOOK_LOADER, inline_predecessor, publish, replace_prompt_literal
from .test_automatic_improvement import reference_case


def dump(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False))


def fake_run(directory, dataset, cases, prompt, passing, *, split="learning", receipt=False):
    source = {GATEWAY: "source-hash"}
    settings = {"planner": "test", "writer": "test", "planEffort": "low", "answerEffort": "low", "decisions": "test",
                "planReviewEnabled": True, "modelTimeoutSeconds": 90}
    record = {"suite": "automatic-improvement", "split": split, "graphVersion": "v2", "evaluationMode": "real_model",
              "settings": settings, "graphPlanReviewEnabled": True, "maxReplans": 2, "maxAnswerRewrites": 1,
              "planInstructionsSha256": digest(prompt.encode()), "sourceSha256": source,
              "inputSha256": {k: digest((dataset / k).read_bytes()) for k in ("learning.json", "evaluation.json")}}
    if receipt:
        record["workerPlanInstructionsSha256"] = record["planInstructionsSha256"]
    dump(directory / "manifest.json", record)
    dump(directory / "matrix.json", [{"case": c["id"], "trial": 1, "mode": "api"} for c in cases])
    for c in cases:
        i = c["id"]
        actual = deepcopy(c["referencePlan"])
        if i not in passing:
            actual["steps"][0]["inputs"]["mode"] = "results"
        models = [{"kind": "PLAN_INITIAL", "id": i, "request_id": i, "outcome": {"data": actual}},
                  {"kind": "REPLAN", "outcome": {"data": "DO_NOT_SEND_REPLANS"}}]
        if receipt:
            for attempt in models:
                attempt["outcome"]["usage"] = {"planInstructionsSha256": digest(prompt.encode())}
        trial = directory / "trials" / f"{i}-1"
        dump(trial / "execution-records.json", {"models": models, "steps": ["PRIVATE_TOOL_PAYLOAD"]})
        dump(trial / "result.json", {"case": i, "trial": 1, "mode": "api", "expectedGraphVersion": "v2",
                                     "view": {"question": c["question"]}, "requestId": i, "evaluationMode": "real_model",
                                     "firstPlan": {"attemptId": i, "modelError": None, **grade_plan(c, actual)}})
    dump(directory / "summary.json", {"automaticImprovement": {"trials": len(cases), "firstPlanPass": len(passing)}})


@pytest.fixture
def study(tmp_path, monkeypatch):
    d = tmp_path / "data"
    def make(split):
        cases = []
        for j in range(1, 4):
            case = reference_case(f"{split} synthetic question {j}", [
                {"id": "explain", "kind": "tool", "tool": "explain_answer", "inputs": {"mode": "concept"}}],
                ("private-run-id",), general=True)
            cases.append({"id": f"{split[0].upper()}10{j}", "steps": 1, "baseline": "private-run-id", **case})
        dump(d / f"{split}.json", cases)
        monkeypatch.setitem(SPLIT_COUNTS, split, {1: 3})
        return cases
    learning, evaluation = make("learning"), make("evaluation")
    args = SimpleNamespace(baseline=tmp_path / "original", dataset=d, output=tmp_path / "proposal", generate=False,
                           env_file=None, model="synthetic-editor", effort="low")
    fake_run(args.baseline, d, learning, PLAN_INSTRUCTIONS, {"L101"})
    return args, learning, evaluation


def example(packet):
    rule_id, rule = next(iter(packet["rules"].items()))
    return {"action": "replace", "rule_id": rule_id, "after": rule["text"] + " 원문을 확인한다.",
            "reason": "synthetic reason", "failure_ids": [packet["failures"][0]["id"]],
            "success_ids": []}


def generate_fake(args, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-only")
    class Editor:
        client = None
        def __init__(self, settings):
            assert settings.model == "synthetic-editor"

        def generate(self, instructions, packet, schema):
            assert "no_change" in instructions and schema is Proposal
            return example(packet), {"inputTokens": 12}
    monkeypatch.setattr(run_plan_proposal, "ProposalModelClient", Editor)
    args.generate = True
    assert run_plan_proposal.run(args) == "replace"
    return load_candidate(args.output, PLAN_INSTRUCTIONS)


def test_preparation_reads_learning_only_and_never_creates_model(study, monkeypatch):
    args, _, _ = study
    (args.dataset / "evaluation.json").unlink()
    monkeypatch.setattr(run_plan_proposal, "ProposalModelClient", lambda *_: pytest.fail("model invoked"))
    assert run_plan_proposal.run(args) == "prepared"
    packet = (args.output / "input.json").read_text()
    assert set(json.loads(packet)) == {"rules", "failures"}
    for forbidden in ("private-run-id", "PRIVATE_TOOL_PAYLOAD", "DO_NOT_SEND_REPLANS", "evaluation synthetic",
                      "learning synthetic question 1"):
        assert forbidden not in packet
    assert not (args.output / "candidate.txt").exists()
    with pytest.raises(FileExistsError):
        run_plan_proposal.run(args)


@pytest.mark.parametrize("bad", ["prompt", "dataset", "matrix", "link", "review"])
def test_reject_incompatible_baselines(study, bad):
    args, _, _ = study
    prompt = PLAN_INSTRUCTIONS
    if bad == "prompt":
        prompt += " "
    elif bad == "dataset":
        with (args.dataset / "learning.json").open("a") as f:
            f.write(" ")
    elif bad == "matrix":
        dump(args.baseline / "matrix.json", [])
    elif bad == "link":
        path = args.baseline / "trials/L101-1/result.json"
        v = json.loads(path.read_bytes())
        v["requestId"] = "other"
        dump(path, v)
    else:
        path = args.baseline / "manifest.json"
        v = json.loads(path.read_bytes())
        v["graphPlanReviewEnabled"] = False
        dump(path, v)
    with pytest.raises(ValueError):
        read_packet(args.baseline, args.dataset, prompt)


def test_model_selects_passage_and_worker_loads_only_validated_candidate(study, monkeypatch, tmp_path):
    args, _, _ = study
    candidate = generate_fake(args, monkeypatch)
    packet = json.loads((args.output / "input.json").read_bytes())
    change = example(packet)
    assert candidate == PLAN_INSTRUCTIONS.replace(packet["rules"][change["rule_id"]]["text"], change["after"], 1)
    assert PlanRulebook((args.output / "candidate.md").read_text()).render() == candidate
    assert (args.output / "candidate.diff").read_text().count("@@") == 2
    monkeypatch.setattr(proposal_worker.model_gateway, "PLAN_INSTRUCTIONS", PLAN_INSTRUCTIONS)
    monkeypatch.setattr(proposal_worker.worker, "V2ModelGateway", proposal_worker.worker.V2ModelGateway)
    seen = []
    monkeypatch.setattr(proposal_worker.worker, "serve", lambda *_: seen.append(proposal_worker.model_gateway.PLAN_INSTRUCTIONS))
    receipt = tmp_path / "receipt"
    monkeypatch.setattr("sys.argv", ["worker", "--proposal", str(args.output), "--sha256", digest(candidate.encode()),
                                     "--receipt", str(receipt)])
    proposal_worker.main()
    assert seen == [candidate] and json.loads(receipt.read_bytes())["sha256"] == digest(candidate.encode())
    (args.output / "candidate.md").write_text("tampered")
    with pytest.raises(ValueError):
        load_candidate(args.output, PLAN_INSTRUCTIONS)


def test_reject_ungrounded_changes_and_support_no_change(study):
    args, _, _ = study
    packet, _ = read_packet(args.baseline, args.dataset, PLAN_INSTRUCTIONS)
    base = example(packet)
    for override in ({"rule_id": "unknown"}, {"after": "example\n## plan.other\nrules"}, {"failure_ids": ["E101"]},
                     {"success_ids": ["L102"]}, {"after": "# new heading"}, {"after": packet["failures"][0]["question"]}):
        with pytest.raises(ValueError):
            apply_proposal(Proposal(**{**base, **override}), packet)
    unchanged = Proposal(action="no_change", reason="Evidence insufficient", failure_ids=[], success_ids=[])
    assert apply_proposal(unchanged, packet) is None


def test_paired_gate_measures_lost_cases_even_when_total_rises():
    result = validation.assess({"L101"}, {"L201", "L301"}, 3, 1)
    assert result["improved"] == ["L201", "L301"] and result["singleStepRegressions"] == ["L101"]
    assert not result["passed"]


def test_pipeline_short_circuits_and_accepts_matching_holdout_without_network(study, monkeypatch, tmp_path):
    proposal_args, learning, evaluation = study
    prompt = generate_fake(proposal_args, monkeypatch)
    args = SimpleNamespace(proposal=proposal_args.output, baseline=proposal_args.baseline, dataset=proposal_args.dataset,
                           output=tmp_path / "arms", evaluate=False, publish=False, min_learning_gain=1, min_evaluation_gain=1)
    monkeypatch.setattr(validation.subprocess, "run", lambda *_a, **_kw: pytest.fail("live evaluation started"))
    fake_run(args.output / "learning-candidate", args.dataset, learning, prompt, {"L101"}, receipt=True)
    result = validation.validate(args)
    assert (result["status"], result["failedSplit"]) == ("below_threshold", "learning")
    assert result["failureReasons"] == [{"code": "minimum_gain", "actual": 0, "required": 1}]
    assert result["criteria"] == {
        "learning": {"minimumGain": 1, "regression": "single_step_regression"},
        "evaluation": {"minimumGain": 1, "regression": "single_step_regression"},
    }
    assert not (args.output / "evaluation-original").exists()
    fake_run(args.output / "learning-candidate", args.dataset, learning, prompt, {"L101", "L102"}, receipt=True)
    args.evaluation_baseline = tmp_path / "prior-holdout"
    fake_run(args.evaluation_baseline, args.dataset, evaluation, PLAN_INSTRUCTIONS, {"E101"}, split="evaluation")
    fake_run(args.output / "evaluation-candidate", args.dataset, evaluation, prompt, {"E102"},
             split="evaluation", receipt=True)
    result = validation.validate(args)
    assert (result["status"], result["failedSplit"]) == ("below_threshold", "evaluation")
    assert result["failureReasons"] == [
        {"code": "minimum_gain", "actual": 0, "required": 1},
        {"code": "single_step_regression", "cases": ["E101"]},
    ]
    fake_run(args.output / "evaluation-candidate", args.dataset, evaluation, prompt, {"E101", "E102"},
             split="evaluation", receipt=True)
    result = validation.validate(args)
    assert result["status"] == "eligible"
    expected = {"1": {"trials": 3, "basePass": 1, "candidatePass": 2}}
    assert result["splits"]["learning"]["steps"] == expected
    assert result["splits"]["evaluation"]["steps"] == expected
    path = args.output / "evaluation-candidate" / "manifest.json"
    bad = json.loads(path.read_bytes())
    bad.pop("workerPlanInstructionsSha256")
    dump(path, bad)
    with pytest.raises(ValueError, match="confirmation"):
        validation.validate(args)


@pytest.mark.parametrize("merged", [False, True])
def test_predecessor_uses_only_verified_prompt_commit(merged):
    original = b'PLAN_INSTRUCTIONS = """Original"""\nOTHER = True\n'
    earlier = replace_prompt_literal(original.decode(), "Original", "Round one").encode()
    repo = {"full_name": "org/repo"}

    def api(method, path, **kwargs):
        assert method == "GET"
        if path == "pulls/50":
            return {"state": "closed" if merged else "open", "merged": merged, "changed_files": 1,
                    "head": {"sha": "previous", "repo": repo}, "base": {"ref": "main", "repo": repo}}
        if path == "pulls/50/files":
            return [{"filename": GATEWAY}]
        if path == "git/commits/previous":
            return {"parents": [{"sha": "initial"}]}
        assert path == f"contents/{GATEWAY}"
        contents = {"previous": earlier, "initial": original}[kwargs["params"]["ref"]]
        return {"content": base64.b64encode(contents).decode()}

    main_source = earlier if merged else original
    expected = ("main" if merged else "previous", earlier)
    assert inline_predecessor(api, "org/repo", "main", 50, "main", main_source, "Round one",
                              digest(original)) == expected
    with pytest.raises(ValueError, match="evaluated baseline"):
        inline_predecessor(api, "org/repo", "main", 50, "main", main_source, "Different", digest(original))


@pytest.mark.parametrize("layout", ["legacy_proposal", "markdown_main", "inline_main"])
def test_publish_creates_single_file_draft_and_reuses_existing_pr(layout):
    original = "원본"
    source = 'PLAN_INSTRUCTIONS = """원본"""\nOTHER = True\n'
    new = '수정된 "규칙"'
    path_to_edit = GATEWAY
    update = replace_prompt_literal(source, original, new)
    markdown = "# 작업\n## plan.rule\n원본\n"
    loader = "# synthetic loader\n"
    edit = None
    source_hash = digest(source.encode())
    legacy_gateway_hash = None
    if layout != "legacy_proposal":
        book = PlanRulebook(markdown)
        revised = book.replace("plan.rule", new)
        original, new = book.render(), revised.render()
        edit = ("plan.rule", markdown, revised.markdown, digest(loader.encode()))
        if layout == "markdown_main":
            source = "PLAN_INSTRUCTIONS = PLAN_RULEBOOK.render()\n"
            source_hash = digest(source.encode())
            update, path_to_edit = revised.markdown, RULEBOOK
        else:
            source = 'PLAN_INSTRUCTIONS = """# 작업\n원본"""\nOTHER = True\n'
            legacy_gateway_hash = digest(source.encode())
            source_hash = "evaluated-hash-after-markdown-migration"
            update = replace_prompt_literal(source, original, new)
    branch_exists = False
    pulls = []
    def github(req):
        nonlocal branch_exists
        path = req.url.path
        body = json.loads(req.content) if req.content else None
        if path.endswith("/git/ref/heads/main"):
            data = {"object": {"sha": "base"}}
        elif "/contents/" in path:
            contents = {RULEBOOK: markdown, RULEBOOK_LOADER: loader, GATEWAY: source}[path.split("/contents/")[1]]
            data = {"content": base64.b64encode(contents.encode()).decode()}
        elif path.endswith("/git/commits/base"):
            data = {"tree": {"sha": "oldtree"}}
        elif path.endswith("/git/trees"):
            assert body["tree"] == [{"path": path_to_edit, "mode": "100644", "type": "blob", "content": update}]
            data = {"sha": "newtree"}
        elif "/git/ref/heads/feat" in path:
            if not branch_exists:
                return httpx.Response(404)
            data = {"object": {"sha": "commit"}}
        elif path.endswith("/git/commits"):
            data = {"sha": "commit"}
        elif path.endswith("/git/refs"):
            branch_exists = True
            data = {}
        elif path.endswith("/git/commits/commit"):
            data = {"parents": [{"sha": "base"}], "tree": {"sha": "newtree"}}
        elif path.endswith("/pulls") and req.method == "POST":
            assert body["draft"] and "L102" not in body["body"]
            assert body["title"] == "에이전트 자동개선 1회" and body["base"] == "main"
            assert ("plan.rule" in body["body"]) == (layout != "legacy_proposal")
            data = {"html_url": "https://example.test/pr/1"}
            pulls.append(data)
        elif path.endswith("/pulls"):
            data = pulls
        else:
            pytest.fail(path)
        return httpx.Response(200, json=data)
    stats = {"learning": validation.assess({"L101"}, {"L101", "L102"}, 3, 1)}
    with httpx.Client(base_url="https://example.test", transport=httpx.MockTransport(github)) as client:
        for _ in range(2):
            assert publish(client, "org/repo", "main", original, new, source_hash, stats, round_number=1,
                           rule_edit=edit, legacy_gateway_hash=legacy_gateway_hash).endswith("/1")
    assert len(pulls) == 1


def test_pipeline_stops_after_one_no_change_response(study, tmp_path, monkeypatch):
    args, _, _ = study
    out = tmp_path / "pipeline-proposal"
    calls = []
    def no_change(editor):
        calls.append(editor.output)
        dump(editor.output / "result.json", {"status": "no_change", "modelCalls": 1})
    monkeypatch.setattr(validation, "run_editor", no_change)
    monkeypatch.setattr(validation, "ensure_run", lambda *_a, **_kw: pytest.fail("evaluation after no_change"))
    monkeypatch.setattr(validation, "publish", lambda *_a, **_kw: pytest.fail("published no_change"))
    pipeline = SimpleNamespace(baseline=args.baseline, dataset=args.dataset, proposal=out,
                               generate_if_missing=True, model="test", effort="low", env_file=None)
    for _ in range(2):
        assert validation.validate(pipeline) == {"status": "no_change", "splits": {}}
    assert calls == [out]


@pytest.mark.parametrize("candidate", ['abc"""', '한글\\\\끝', 'line\n"quote"', '"""code"""\n다음', "복원\r\n끝"])
def test_python_source_round_trip_for_candidate_text(candidate):
    source = 'α = "테스트"\nPLAN_INSTRUCTIONS = """기존 값"""\nx = 2\n'
    updated = replace_prompt_literal(source, "기존 값", candidate)
    assert updated.startswith('α = "테스트"\n') and updated.endswith('\nx = 2\n')


def test_evaluator_rejects_first_plan_or_replan_from_another_worker():
    from .plan_proposal import verify_attempt_prompt
    rows = [{"kind": k, "outcome": {"usage": {"planInstructionsSha256": "candidate"}}}
            for k in ("PLAN_INITIAL", "REPLAN")]
    verify_attempt_prompt(rows, "candidate")
    rows[1]["outcome"]["usage"] = None
    with pytest.raises(ValueError, match="worker"):
        verify_attempt_prompt(rows, "candidate")


def test_recorded_model_output_failure_is_audited_and_never_editor_evidence(study):
    args, _, _ = study
    root = args.baseline / "trials/L102-1"
    logs = json.loads((root / "execution-records.json").read_text())
    logs["models"][0]["outcome"] = {"error": "MODEL_OUTPUT_TRUNCATED", "data": None}
    dump(root / "execution-records.json", logs)
    result = json.loads((root / "result.json").read_text())
    result["firstPlan"].update(modelError="MODEL_OUTPUT_TRUNCATED", failures=[{"check": "plan_missing"}])
    dump(root / "result.json", result)
    packet, audit = read_packet(args.baseline, args.dataset, PLAN_INSTRUCTIONS)
    assert audit["missingPlans"] == [{"id": "L102", "modelError": "MODEL_OUTPUT_TRUNCATED"}]
    assert "L102" not in json.dumps(packet)


def test_editor_uses_six_thousand_token_limit_without_changing_base_client(monkeypatch):
    from kplasma_agent.config import Settings
    from kplasma_agent.model_client import ModelClient

    limits = []

    def fake_request(_client, _instructions, _payload, _observation, **options):
        limits.append(options["max_output_tokens"])
        return SimpleNamespace(output_text=json.dumps({
            "action": "no_change", "reason": "synthetic", "failure_ids": [], "success_ids": [],
        })), {}

    monkeypatch.setattr(ModelClient, "_request", fake_request)
    base = ModelClient(Settings())
    editor = run_plan_proposal.ProposalModelClient(Settings())
    for client in (base, editor):
        client.generate("instructions", {}, Proposal)
    assert limits == [3000, 6000]


def test_planner_uses_rule_bodies_without_markdown_metadata():
    source_lines = PLAN_RULEBOOK.markdown.splitlines()
    expected = "\n".join(line for line in source_lines if not line.startswith("## "))
    assert PLAN_INSTRUCTIONS == expected


def test_rule_id_disambiguates_identical_text_and_preserves_neighbors():
    original = "# 예시\n## plan.first\n같은 본문\n## plan.second\n같은 본문\n"
    book = PlanRulebook(original)
    revised = book.replace("plan.second", "새 본문")
    assert revised.render() == "# 예시\n같은 본문\n새 본문"
    assert revised.rules["plan.first"] == book.rules["plan.first"]
    assert revised.markdown.count("## plan.second") == 1
    with pytest.raises(ValueError, match="duplicate"):
        PlanRulebook(original.replace("plan.second", "plan.first"))


def test_known_storage_migration_preserves_evaluation_comparability(study):
    args, _, _ = study
    original = validation.manifest(args.baseline)
    original["sourceSha256"] = {GATEWAY: validation.PRE_MARKDOWN_GATEWAY, "another.py": "same"}
    migrated = deepcopy(original)
    migrated["sourceSha256"].update({
        GATEWAY: validation.MARKDOWN_GATEWAY, validation.RULEBOOK_LOADER: validation.MARKDOWN_LOADER,
    })
    assert validation.comparable(migrated) == validation.comparable(original)
    migrated["sourceSha256"]["another.py"] = "different"
    assert validation.comparable(migrated) != validation.comparable(original)


def test_repeat_gate_requires_same_core_error_and_three_baseline_passes():
    from .regression_recheck import confirmed_errors

    ok = {"pass": True, "failures": []}
    bad = {"pass": False, "failures": [{"check": "fields", "step": "compare", "actual": ["a"]}]}
    other = {"pass": False, "failures": [{"check": "fields", "step": "compare", "actual": ["b"]}]}
    truncated = {"pass": False, "modelError": "MODEL_OUTPUT_TRUNCATED", "failures": [{"check": "plan_missing"}]}
    assert confirmed_errors([ok] * 3, [other, ok, bad]) == []
    assert confirmed_errors([bad, ok, ok], [bad, bad, ok]) == []
    assert confirmed_errors([ok] * 3, [ok, truncated, truncated]) == []
    assert confirmed_errors([ok] * 3, [ok, bad, bad]) == [{**bad["failures"][0], "trials": 2}]


@pytest.mark.parametrize(("failed_split", "confirmed"), [("learning", True), ("learning", False), ("evaluation", False)])
def test_automatic_followup_keeps_approved_comparator_and_uses_learning_feedback(
    study, monkeypatch, tmp_path, failed_split, confirmed,
):
    proposal_args, cases, _ = study
    parent = generate_fake(proposal_args, monkeypatch)
    args = SimpleNamespace(proposal=proposal_args.output, baseline=proposal_args.baseline, dataset=proposal_args.dataset,
                           output=tmp_path / "arms", evaluate=True, publish=False, max_followups=1,
                           min_learning_gain=1, min_evaluation_gain=1)
    saved = args.output / "learning-candidate"
    fake_run(saved, args.dataset, cases, parent, {"L102", "L103"}, receipt=True)
    learning = {"confirmedRegressions": ["L101"] if confirmed else [], "improved": ["L102", "L103"],
                "rechecks": [{"case": "L101", "repeatedErrors": [{"check": "mode", "trials": 2}]}] if confirmed else []}
    seen = []

    def record(current):
        seen.append(current)
        return {"status": "below_threshold", "failedSplit": failed_split, "round": len(seen),
                "splits": {"learning": learning, "evaluation": {"improved": ["E101"], "regressed": ["E102"]}}}

    monkeypatch.setattr(validation, "run_and_record", record)
    results = validation.run_pipeline(args)
    assert len(results) == 2
    assert seen[1].baseline == args.baseline
    assert seen[1].editor_baseline == saved
    assert seen[1].parent_proposal == args.proposal
    assert seen[1].feedback == {key: learning[key] for key in ("confirmedRegressions", "rechecks")}
    assert "E101" not in repr(seen[1].feedback) and "E102" not in repr(seen[1].feedback)
    assert not seen[1].proposal.exists()


def test_editor_builds_new_rule_on_previous_candidate_with_only_failures(study, monkeypatch, tmp_path):
    args, cases, _ = study
    parent = generate_fake(args, monkeypatch)
    previous = args.output
    args.baseline = tmp_path / "previous-learning"
    fake_run(args.baseline, args.dataset, cases, parent, {"L102", "L103"}, receipt=True)
    args.output = tmp_path / "followup"
    args.parent_proposal = previous
    args.feedback = {"confirmedRegressions": ["L101"], "improved": ["L102", "L103"], "rechecks": [
        {"case": "L101", "repeatedErrors": [{"check": "mode", "trials": 2}]}
    ]}
    child = generate_fake(args, monkeypatch)
    packet = json.loads((args.output / "input.json").read_bytes())
    assert packet["confirmedRegressions"] == args.feedback["rechecks"]
    assert set(packet) == {"rules", "failures", "confirmedRegressions"}
    assert [r["id"] for r in packet["failures"]] == ["L101"]
    before = json.loads((previous / "response.json").read_bytes())["data"]
    assert packet["rules"][before["rule_id"]]["text"] == before["after"]
    assert child != parent and load_candidate(args.output, PLAN_INSTRUCTIONS) == child


@pytest.mark.parametrize("legacy_layout", [False, True])
def test_live_pipeline_continues_past_one_retry_until_both_gates_pass(tmp_path, monkeypatch, legacy_layout):
    args = SimpleNamespace(output=tmp_path / "arms", proposal=tmp_path / "proposal",
                           baseline=tmp_path / "approved", evaluate=True, max_followups=None)
    first = args.output / "followup"
    second = first / "evaluation" / "followup" if legacy_layout else args.output / "followup-0002"
    if legacy_layout:
        (second / "proposal").mkdir(parents=True)
    seen = []

    def record(current):
        seen.append(current)
        if len(seen) == 4:
            return {"status": "eligible"}
        split = "evaluation" if len(seen) % 2 else "learning"
        return {"status": "below_threshold", "round": len(seen), "failedSplit": split,
                "splits": {"learning": {}, split: {}}}

    monkeypatch.setattr(validation, "run_and_record", record)
    results = validation.run_pipeline(args)
    assert [result["status"] for result in results] == ["below_threshold"] * 3 + ["eligible"]
    assert [item.proposal for item in seen] == [args.proposal, first / "proposal", second / "proposal",
                                               args.output / "followup-0003/proposal"]
    assert all(item.baseline == args.baseline for item in seen)
    assert all(item.evaluation_baseline == args.output / "evaluation-original" for item in seen[1:])
    assert all(child.parent_proposal == parent.proposal and child.editor_baseline == parent.output / "learning-candidate"
               for parent, child in zip(seen, seen[1:]))


def test_confirmed_repeat_supplies_a_plan_when_saved_attempt_has_no_plan(study, tmp_path):
    from . import regression_recheck
    from .plan_proposal import editor_example, read_packet

    args, cases, _ = study
    path = tmp_path / "learning"
    fake_run(path, args.dataset, cases, PLAN_INSTRUCTIONS, {"L102", "L103"})
    case = cases[0]
    trial = path / "trials/L101-1"
    models = json.loads((trial / "execution-records.json").read_bytes())
    wrong_plan = models["models"][0]["outcome"]["data"]
    models["models"][0]["outcome"] = {"error": "MODEL_OUTPUT_TRUNCATED"}
    dump(trial / "execution-records.json", models)
    result = json.loads((trial / "result.json").read_bytes())
    result["firstPlan"] = {"attemptId": "L101", "modelError": "MODEL_OUTPUT_TRUNCATED", **grade_plan(case, None)}
    dump(trial / "result.json", result)

    wrong = {"plan": wrong_plan, "modelError": None, **grade_plan(case, wrong_plan)}
    correct = {"plan": case["referencePlan"], "modelError": None, "pass": True, "failures": []}
    original_read = regression_recheck.read_arm

    def read_repeat(directory, *_):
        if directory == "baseline":
            return {"L101": [correct] * 3}, ["b1", "b2", "b3"]
        if directory == "candidate":
            return {"L101": [wrong, correct, wrong]}, ["c1", "c2", "c3"]
        return original_read(directory, *_)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(regression_recheck, "read_arm", read_repeat)
        repeats = regression_recheck.summarize({"L101": case}, ("baseline", "hash"), ("candidate", "hash"))
    packet, audit = read_packet(path, args.dataset, PLAN_INSTRUCTIONS, feedback={
        "confirmedRegressions": ["L101"], "improved": [], "rechecks": repeats,
    })
    assert audit["failuresWithPlan"] == 0
    assert packet["failures"][0]["actual"] == editor_example(case, wrong_plan)["actual"]
    assert packet["confirmedRegressions"][0]["repeatedErrors"][0]["trials"] == 2


def test_saved_learning_regression_cannot_publish_without_repeat_evidence(study, monkeypatch, tmp_path):
    proposal_args, learning, _ = study
    candidate = generate_fake(proposal_args, monkeypatch)
    args = SimpleNamespace(
        proposal=proposal_args.output, baseline=proposal_args.baseline, dataset=proposal_args.dataset,
        output=tmp_path / "arms", evaluate=False, publish=True, min_learning_gain=1, min_evaluation_gain=1,
    )
    arm = args.output / "learning-candidate"
    fake_run(arm, args.dataset, learning, candidate, {"L102", "L103"}, receipt=True)
    editor = json.loads((args.proposal / "audit.json").read_bytes())

    def scores(directory, *_args, **_kwargs):
        return ({"L102", "L103"} if directory == arm else {"L201"}), editor

    monkeypatch.setattr(validation, "read_scores", scores)
    with pytest.raises(ValueError, match="Repeat evidence is required"):
        validation.validate(args)
