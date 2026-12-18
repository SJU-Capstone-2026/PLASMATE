"""Pair first-plan scores, gate the holdout, and optionally publish one verified draft PR."""

import argparse
from collections import Counter
import fcntl
from itertools import count
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from types import SimpleNamespace

import httpx

from .automatic_improvement import SPLIT_COUNTS
from .dashboard_data import RUN_ID, list_runs, read_json, registry_for, save_completion, write_snapshot
from .plan_proposal import digest, load_candidate, read_rulebook, read_trials
from .proposal_pr import GATEWAY, RULEBOOK_LOADER, github_token, publish
from .regression_recheck import summarize as summarize_rechecks
from .run_plan_proposal import EDITOR_EFFORT, EDITOR_MODEL, run as run_editor

PRE_MARKDOWN_GATEWAY = "eb500ba5a1ee677a35e75dd91eb722e811bd2f568f749774064ae58656af8917"
MARKDOWN_GATEWAY = "7a7c242806b9af4fa3df0008c1001b2d4228b9a142408a3dad9772b0676b0e31"
MARKDOWN_LOADER = "9a3a3f76a891de4a89ee1854accb972a12495ffe593f82997491c9542dcc4d22"


def assess(base_ids, candidate_ids, total, minimum_gain):
    gained = sorted(candidate_ids - base_ids)
    lost = sorted(base_ids - candidate_ids)
    single_step_losses = [i for i in lost if i[1] == "1"]
    return {"trials": total, "basePass": len(base_ids), "candidatePass": len(candidate_ids),
            "improved": gained, "regressed": lost, "singleStepRegressions": single_step_losses,
            "minimumGain": minimum_gain, "passed": len(gained) - len(lost) >= minimum_gain and not single_step_losses}


def failure_reasons(group):
    reasons = []
    gain = group["candidatePass"] - group["basePass"]
    if gain < group["minimumGain"]:
        reasons.append({"code": "minimum_gain", "actual": gain, "required": group["minimumGain"]})
    if "confirmedRegressions" in group:
        if group["confirmedRegressions"]:
            reasons.append({"code": "confirmed_regression", "cases": group["confirmedRegressions"]})
    elif group["singleStepRegressions"]:
        reasons.append({"code": "single_step_regression", "cases": group["singleStepRegressions"]})
    return reasons


def manifest(directory):
    return json.loads((directory / "manifest.json").read_bytes())


def comparable(run):
    settings = run["settings"]
    keys = ("planner", "planEffort", "writer", "answerEffort", "decisions", "planReviewEnabled", "modelTimeoutSeconds")
    sources = run["sourceSha256"].copy()
    # Only this verified storage migration is equivalent to the old inline prompt.
    # The caller still checks the effective prompt hash for each evaluation arm.
    if sources.get(GATEWAY) == MARKDOWN_GATEWAY and sources.get(RULEBOOK_LOADER) == MARKDOWN_LOADER:
        sources[GATEWAY] = PRE_MARKDOWN_GATEWAY
        sources.pop(RULEBOOK_LOADER)
    return (run["inputSha256"], sources, run["maxReplans"], run["maxAnswerRewrites"],
            {k: settings[k] for k in keys})


def read_scores(directory, dataset, prompt, split, *, candidate):
    run = manifest(directory)
    if candidate and run.get("workerPlanInstructionsSha256") != digest(prompt.encode()):
        raise ValueError("Missing candidate-worker prompt confirmation")
    passed, _, audit = read_trials(directory, dataset, prompt, split)
    return {r["id"] for r in passed}, audit


def ensure_run(args, split, name, *, prompt, candidate, recheck_cases=()):
    output = args.output / name
    if output.exists() or not args.evaluate:
        return output
    command = [sys.executable, "-m", "evals.run_flow", "--suite", "automatic-improvement", "--mode", "api",
               "--graph-version", "v2", "--split", split, "--dataset", str(args.dataset), "--output", str(output),
               "--live", "--bundle", str(args.bundle), "--connection", str(args.connection),
               "--env-file", str(args.env_file), "--match-run", str(args.baseline),
               "--expected-prompt-sha256", digest(prompt.encode())]
    if baseline_rulebook := getattr(args, "baseline_rulebook", None):
        command.extend(["--baseline-rulebook", str(baseline_rulebook)])
    if candidate:
        command.extend(["--proposal", str(args.proposal)])
    for case_id in recheck_cases:
        command.extend(["--recheck-case", case_id])
    subprocess.run(command, check=True)
    return output


def recheck(args, split, group, baseline, candidate, fingerprint):
    lost = group["regressed"]
    reports = []
    if lost:
        paths = []
        for arm, prompt in (("baseline", baseline), ("candidate", candidate)):
            path = ensure_run(args, split, f"rechecks/{split}-{arm}", prompt=prompt,
                              candidate=arm == "candidate", recheck_cases=lost)
            data = manifest(path)
            prompt_hash = digest(prompt.encode())
            if (comparable(data) != fingerprint or data["recheckCases"] != lost
                    or data["suite"] != "automatic-improvement" or data["split"] != split
                    or data["evaluationMode"] != "real_model" or data["graphPlanReviewEnabled"] is not True
                    or data["planInstructionsSha256"] != prompt_hash
                    or data["workerPlanInstructionsSha256"] != prompt_hash):
                raise ValueError("Repeat comparison uses different inputs, worker prompt or review settings")
            paths.append((path, prompt_hash))
        cases = json.loads((args.dataset / f"{split}.json").read_bytes())
        reports = summarize_rechecks({case["id"]: case for case in cases if case["id"] in lost}, *paths)
    confirmed = [row["case"] for row in reports if row["repeatedErrors"]]
    group.update(rechecks=reports, confirmedRegressions=confirmed,
                 passed=group["candidatePass"] - group["basePass"] >= group["minimumGain"] and not confirmed)


def validate(args):
    baseline_rulebook = getattr(args, "baseline_rulebook", None)
    book = read_rulebook(baseline_rulebook)
    baseline_prompt = book.render()
    source = manifest(args.baseline)
    if source["planInstructionsSha256"] != digest(baseline_prompt.encode()):
        raise ValueError("The approved rulebook differs from the saved baseline prompt")
    fingerprint = comparable(source)
    if not args.proposal.exists() and args.generate_if_missing:
        run_editor(SimpleNamespace(
            baseline=getattr(args, "editor_baseline", args.baseline), dataset=args.dataset, output=args.proposal,
            generate=True, env_file=args.env_file, model=args.model, effort=args.effort,
            baseline_rulebook=baseline_rulebook, parent_proposal=getattr(args, "parent_proposal", None),
            feedback=getattr(args, "feedback", None),
        ))
    proposal_result = json.loads((args.proposal / "result.json").read_bytes())
    if proposal_result["status"] in {"no_change", "no_editable_failures"}:
        return {"status": proposal_result["status"], "splits": {}}
    candidate = load_candidate(args.proposal, baseline_prompt, book=book)
    if getattr(args, "max_followups", 0) != 0 and not (args.proposal / "candidate.md").is_file():
        raise ValueError("An automatic follow-up requires a proposal recorded with Markdown rule IDs")
    if candidate == baseline_prompt:
        return {"status": "no_change", "splits": {}}
    audit = json.loads((args.proposal / "audit.json").read_bytes())
    if audit["splitSha256"] != source["inputSha256"]["learning.json"]:
        raise ValueError("Proposal does not belong to this learning dataset")
    editor_attempts = None
    if parent := audit.get("parentProposal"):
        evidence_run = (args.proposal / audit["evidenceBaseline"]).resolve()
        parent_prompt = load_candidate(args.proposal / parent, baseline_prompt, book=book)
        if comparable(manifest(evidence_run)) != fingerprint:
            raise ValueError("Editor evidence differs from the approved baseline setup")
        _, editor_audit = read_scores(evidence_run, args.dataset, parent_prompt, "learning", candidate=True)
        editor_attempts = editor_audit["firstAttemptsSha256"]
    groups = {}
    recheck_learning = args.evaluate or (args.output / "rechecks").is_dir()
    criteria = {
        "learning": {"minimumGain": args.min_learning_gain,
                     "regression": "confirmed_regression" if recheck_learning else "single_step_regression"},
        "evaluation": {"minimumGain": args.min_evaluation_gain, "regression": "single_step_regression"},
    }
    result = {"status": "eligible", "candidateSha256": digest(candidate.encode()), "splits": groups,
              "criteria": criteria}
    for split, gain in (("learning", args.min_learning_gain), ("evaluation", args.min_evaluation_gain)):
        if split == "learning":
            original = args.baseline
        else:
            original = getattr(args, "evaluation_baseline", None) or ensure_run(
                args, split, "evaluation-original", prompt=baseline_prompt, candidate=False,
            )
        if comparable(manifest(original)) != fingerprint:
            raise ValueError("Baseline data, runtime sources or model settings changed")
        base_ids, base_audit = read_scores(original, args.dataset, baseline_prompt, split, candidate=False)
        if split == "learning" and (editor_attempts or base_audit["firstAttemptsSha256"]) != audit["firstAttemptsSha256"]:
            raise ValueError("Learning baseline differs from the editor's recorded attempts")
        modified = ensure_run(args, split, f"{split}-candidate", prompt=candidate, candidate=True)
        if comparable(manifest(modified)) != fingerprint:
            raise ValueError("Candidate data, runtime sources or model settings changed")
        candidate_ids, _ = read_scores(modified, args.dataset, candidate, split, candidate=True)
        group = groups[split] = assess(base_ids, candidate_ids, base_audit["trials"], gain)
        base_steps = Counter(int(case_id[1]) for case_id in base_ids)
        candidate_steps = Counter(int(case_id[1]) for case_id in candidate_ids)
        group["steps"] = {
            str(step): {"trials": trials, "basePass": base_steps[step], "candidatePass": candidate_steps[step]}
            for step, trials in SPLIT_COUNTS[split].items()
        }
        if split == "learning":
            if recheck_learning:
                (args.output / "rechecks").mkdir(exist_ok=True)
                recheck(args, split, group, baseline_prompt, candidate, fingerprint)
            elif args.publish and group["passed"] and group["regressed"]:
                raise ValueError("Repeat evidence is required before publishing a candidate with learning regressions")
        if not group["passed"]:
            result.update(status="below_threshold", failedSplit=split, failureReasons=failure_reasons(group))
            break

    return result


def publish_validated(args, result):
    book = read_rulebook(getattr(args, "baseline_rulebook", None))
    baseline_prompt = book.render()
    candidate = load_candidate(args.proposal, baseline_prompt, book=book)
    if digest(candidate.encode()) != result["candidateSha256"]:
        raise ValueError("The validated candidate changed before publication")
    audit = json.loads((args.proposal / "audit.json").read_bytes())
    source_hash = manifest(args.baseline)["sourceSha256"][GATEWAY]
    rule_edit = legacy_gateway_hash = None
    if "rulebookSha256" in audit:
        sources = manifest(args.output / "evaluation-candidate")["sourceSha256"]
        revised = read_rulebook(args.proposal / "candidate.md")
        rules = tuple(rule_id for rule_id, rule in book.rules.items() if rule.text != revised.rules[rule_id].text)
        rule_edit = (rules, book.markdown, revised.markdown, sources[RULEBOOK_LOADER])
        source_hash = sources[GATEWAY]
        if source_hash == MARKDOWN_GATEWAY and sources[RULEBOOK_LOADER] == MARKDOWN_LOADER:
            legacy_gateway_hash = PRE_MARKDOWN_GATEWAY
    with httpx.Client(base_url="https://api.github.com", timeout=30, headers={
        "Authorization": f"Bearer {github_token(args.repo)}", "Accept": "application/vnd.github+json",
    }) as client:
        return publish(client, args.repo, args.base, baseline_prompt, candidate, source_hash, result["splits"],
                       round_number=result["round"], rule_edit=rule_edit, legacy_gateway_hash=legacy_gateway_hash,
                       parent_pr=getattr(args, "parent_pr", None))


def run_and_record(args):
    try:
        result = validate(args)
    except Exception:
        if (args.proposal / "input.json").is_file():
            try:
                save_completion(args, {"status": "error"})
            except (OSError, ValueError, KeyError, TypeError):
                print("관리자 대시보드에 오류 상태를 저장할 수 없습니다.", file=sys.stderr)
        raise
    entry = save_completion(args, result)
    result["round"] = entry["round"]
    if entry["pullRequest"]:
        result["pullRequest"] = entry["pullRequest"]
    elif args.publish and result["status"] == "eligible":
        try:
            result["pullRequest"] = publish_validated(args, result)
        except (httpx.HTTPError, ValueError, OSError) as error:
            result["publicationError"] = (
                f"GitHub HTTP {error.response.status_code}" if isinstance(error, httpx.HTTPStatusError)
                else str(error) if isinstance(error, ValueError) else type(error).__name__
            )
            save_completion(args, result)
            raise
        save_completion(args, result)
    return result


def select_baseline(args):
    registry = registry_for(args.dashboard_baseline)
    output = args.output.resolve()
    pin = output.with_name(f".{output.name}.baseline.json")
    saved = read_json(pin) if pin.is_file() else None
    if saved is None:
        if args.proposal.exists() or args.output.exists():
            raise ValueError("Supply --baseline to resume a run created without automatic baseline selection")
        latest = max((row for row in list_runs(registry) if row["status"] == "eligible"),
                     key=lambda row: row["round"], default=None)
        run_id = latest["id"] if latest else None
    else:
        run_id = saved["runId"]

    selected = {"baseline": args.dashboard_baseline}
    prompt_hash = None
    label = "초기 기준본"
    if run_id is not None:
        if not RUN_ID.fullmatch(run_id):
            raise ValueError("Invalid approved baseline run ID")
        record = read_json(registry / f"{run_id}.json")
        files = record.get("_candidateArtifacts")
        label = f"자동개선 {record['round']}회"
        if record["status"] != "eligible" or not files:
            raise ValueError(f"{label} cannot be loaded as an approved baseline. Check the saved artifacts.")
        rulebook = (registry.parent / files["rulebook"]).resolve()
        arms = (registry.parent / files["evaluation"]).resolve()
        prompt_hash = record["candidateSha256"]
        if digest(read_rulebook(rulebook).render().encode()) != prompt_hash:
            raise ValueError(f"{label} rulebook differs from the approved prompt")
        for split in ("learning", "evaluation"):
            receipt = manifest(arms / f"{split}-candidate")
            if (receipt["split"] != split or receipt["planInstructionsSha256"] != prompt_hash
                    or receipt.get("workerPlanInstructionsSha256") != prompt_hash
                    or receipt["graphPlanReviewEnabled"] is not True
                    or receipt["settings"]["planReviewEnabled"] is not True):
                raise ValueError(f"{label} {split} baseline differs from the approved evaluation")
        predecessor = re.fullmatch(rf"https://github\.com/{re.escape(args.repo)}/pull/([1-9][0-9]*)",
                                   record.get("pullRequest") or "", re.IGNORECASE)
        selected.update(baseline=arms / "learning-candidate", evaluation_baseline=arms / "evaluation-candidate",
                        baseline_rulebook=rulebook, parent_pr=int(predecessor[1]) if predecessor else None)
    if saved is None:
        pin.parent.mkdir(parents=True, exist_ok=True)
        write_snapshot(pin, {"runId": run_id, "candidateSha256": prompt_hash})
    elif saved["candidateSha256"] != prompt_hash:
        raise ValueError("The approved prompt for this run has changed")
    print(f"비교 기준본 · {label}", file=sys.stderr, flush=True)
    return SimpleNamespace(**{**vars(args), **selected})


def run_pipeline(args):
    if args.baseline is None:
        args = select_baseline(args)
    results = []
    root = args.output
    for index in count():
        result = run_and_record(args)
        results.append(result)
        if result["status"] != "below_threshold" or index == args.max_followups:
            break
        learning = result["splits"]["learning"]
        feedback = {key: learning.get(key, []) for key in ("confirmedRegressions", "rechecks")}
        evaluation_baseline = getattr(args, "evaluation_baseline", None)
        if evaluation_baseline is None and "evaluation" in result["splits"]:
            evaluation_baseline = args.output / "evaluation-original"
        directory = root / ("followup" if index == 0 else f"followup-{index + 1:04d}")
        legacy = args.output / "followup"
        if not directory.exists() and (legacy / "proposal").exists():
            directory = legacy
        split_label = {"learning": "학습", "evaluation": "평가"}[result["failedSplit"]]
        print(f"{result['round']}회차 {split_label} 미달. 학습용 로그로 다음 수정안을 생성합니다.", flush=True)
        args = SimpleNamespace(**{
            **vars(args), "proposal": directory / "proposal", "output": directory / "evaluation",
            "generate_if_missing": True, "evaluation_baseline": evaluation_baseline,
            "editor_baseline": args.output / "learning-candidate",
            "parent_proposal": args.proposal, "feedback": feedback,
        })
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("dataset", "proposal", "output"):
        parser.add_argument(f"--{name}", required=True, type=Path)
    parser.add_argument("--baseline", type=Path, help="Pin an explicit learning baseline instead of auto-selecting")
    parser.add_argument("--evaluation-baseline", type=Path, help="Saved holdout run for the current baseline prompt")
    parser.add_argument("--baseline-rulebook", type=Path, help="Frozen Markdown for the approved comparison prompt")
    parser.add_argument("--dashboard-baseline", type=Path,
                        help="Initial dashboard run. Omit --baseline to use the latest approved round in that history.")
    parser.add_argument("--parent-pr", type=int, help="Verified predecessor PR when the candidate depends on a prior round")
    parser.add_argument("--min-learning-gain", required=True, type=int, help="Minimum additional first-pass cases")
    parser.add_argument("--min-evaluation-gain", required=True, type=int)
    parser.add_argument("--evaluate", action="store_true", help="Run missing evaluation arms with real models")
    parser.add_argument("--generate-if-missing", action="store_true", help="Generate one proposal before evaluation")
    parser.add_argument("--max-followups", type=int,
                        help="Optional limit on additional proposals after either gate fails (default: no live limit)")
    parser.add_argument("--model", default=EDITOR_MODEL, help="Editor model")
    parser.add_argument("--effort", default=EDITOR_EFFORT, help="Editor reasoning effort")
    for name in ("bundle", "connection", "env-file"):
        parser.add_argument(f"--{name}", type=Path)
    parser.add_argument("--publish", action=argparse.BooleanOptionalAction, default=True,
                        help="Automatically open a draft PR when both gates pass (default)")
    parser.add_argument("--repo", default="SJU-Capstone-2026/PLASMATE")
    parser.add_argument("--base", default="main")
    args = parser.parse_args()
    if args.baseline is None:
        if args.dashboard_baseline is None:
            parser.error("Supply --dashboard-baseline for automatic selection or --baseline for an explicit baseline")
        if args.evaluation_baseline or args.baseline_rulebook or args.parent_pr:
            parser.error("Manual comparison inputs require --baseline")
    if not (1 <= args.min_learning_gain <= 100 and 1 <= args.min_evaluation_gain <= 50):
        parser.error("Supply positive gain thresholds within the size of each split")
    if args.evaluate and not all((args.bundle, args.connection, args.env_file)):
        parser.error("--evaluate requires --bundle, --connection, --env-file")
    if args.generate_if_missing and not args.evaluate:
        parser.error("--generate-if-missing requires --evaluate")
    if args.max_followups is None and not args.evaluate:
        args.max_followups = 0
    if args.max_followups is not None and args.max_followups < 0:
        parser.error("--max-followups must be nonnegative")
    if not args.evaluate and args.max_followups:
        parser.error("Positive --max-followups requires --evaluate")
    if args.parent_pr is not None and args.parent_pr < 1:
        parser.error("--parent-pr must be a positive pull request number")
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", args.repo):
        parser.error("Expected an OWNER/REPO")
    os.umask(0o077)
    lock_path = args.output.resolve().with_name(f".{args.output.name}.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        results = run_pipeline(args)
    print(json.dumps(results[0] if len(results) == 1 else results, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
