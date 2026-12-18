"""Read V2 experiment journals and persist private dashboard snapshots."""

from collections import defaultdict
from datetime import datetime, timezone
import fcntl
from hashlib import sha256
import json
from math import isfinite
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile

ARMS = ("learning-candidate", "evaluation-original", "evaluation-candidate")
RUN_ID = re.compile(r"[a-f0-9]{32}")
CASES = re.compile(r"[LE][1-4][0-9]{2}")


def read_json(path):
    return json.loads(path.read_bytes())


def registry_for(baseline):
    return baseline.resolve().parent / ("dashboard-" + baseline.resolve().name)


def write_snapshot(target, record):
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=target.parent, delete=False) as pending:
        temp = Path(pending.name)
        try:
            json.dump(record, pending, ensure_ascii=False, allow_nan=False)
            pending.close()
            temp.replace(target)
        finally:
            temp.unlink(missing_ok=True)


def _measurements(directory):
    ledger = directory / "step-timings.jsonl"
    if not ledger.is_file():
        return {}
    measurements = {}
    for line in ledger.read_text().splitlines(keepends=True):
        if not line.endswith("\n"):
            continue  # A worker may have been interrupted during the last append.
        event = json.loads(line)
        duration = event["milliseconds"]
        if type(duration) in (int, float) and isfinite(duration) and duration >= 0:
            measurements.setdefault(event["id"], duration)
    return measurements


def add_usage(totals, usage):
    totals["calls"] += 1
    if not isinstance(usage, dict):
        return
    incoming = usage.get("inputTokens", usage.get("input_tokens"))
    outgoing = usage.get("outputTokens", usage.get("output_tokens"))
    if type(incoming) is int and type(outgoing) is int and min(incoming, outgoing) >= 0:
        totals["measured"] += 1
        totals["input"] += incoming
        totals["output"] += outgoing


def _token_totals():
    return {"calls": 0, "measured": 0, "input": 0, "output": 0}


def read_arm(directory):
    manifest = read_json(directory / "manifest.json")
    score = read_json(directory / "summary.json")["automaticImprovement"]
    matrix = read_json(directory / "matrix.json")
    if (len(matrix) != score["trials"]
            or len({row["case"] for row in matrix}) != len(matrix)
            or any(not CASES.fullmatch(row["case"]) or row["trial"] != 1 or row["mode"] != "api" for row in matrix)):
        raise ValueError("Expected a complete automatic-improvement evaluation matrix")
    timings = _measurements(directory)
    tools = defaultdict(lambda: {"calls": 0, "successes": 0, "partial": 0, "failed": 0, "unknown": 0,
                                 "timed": 0, "milliseconds": 0})
    models = defaultdict(_token_totals)
    for row in matrix:
        record = read_json(directory / "trials" / (row["case"] + "-1") / "execution-records.json")
        planned = {(p["revision"], s["id"]): s.get("tool") or s["kind"]
                   for p in record["plans"] for s in p["plan"]["steps"]}
        for step in record["steps"]:
            tool = planned.get((step["plan_revision"], step["step_id"]), "unknown")
            stats = tools[tool]
            stats["calls"] += 1
            status = (step.get("result") or {}).get("status")
            bucket = {"verified": "successes", "empty": "successes",
                      "partial": "partial", "failed": "failed"}.get(status, "unknown")
            stats[bucket] += 1
            if step["id"] in timings:
                stats["timed"] += 1
                stats["milliseconds"] += timings[step["id"]]
        for model in record["models"]:
            add_usage(models[model["kind"]], (model.get("outcome") or {}).get("usage"))
    return {"startedAt": manifest.get("startedAt"), "planner": manifest["settings"].get("planner"),
            "effort": manifest["settings"].get("planEffort"),
            "score": {"trials": score["trials"], "firstPass": score["firstPlanPass"],
                      "finalPass": score["finalDeterministicPass"],
                      "steps": {k: {"trials": v["trials"], "firstPass": v["firstPlanPass"]}
                                for k, v in score.get("bySteps", {}).items()}},
            "tools": dict(tools), "models": dict(models)}


def _comparison_round(registry, record, baseline=None):
    started = (baseline or {}).get("startedAt")
    prompt = (baseline or {}).get("planInstructionsSha256")
    evaluation = record.get("arms", {}).get("evaluation-original")
    if not (started and prompt) and not (evaluation and evaluation.get("startedAt")):
        return None

    matches = []
    for path in registry.glob("*.json"):
        if not RUN_ID.fullmatch(path.stem):
            continue
        previous = read_json(path)
        number = previous.get("round")
        if number is None or number >= record["round"]:
            continue
        arms = previous.get("arms", {})
        if started and prompt:
            same_run = (previous.get("candidateSha256") == prompt
                        and arms.get("learning-candidate", {}).get("startedAt") == started)
        else:
            # Older snapshots only retain the reused holdout run.
            same_run = arms.get("evaluation-candidate") == evaluation
        if same_run:
            matches.append(number)
    return matches[0] if len(matches) == 1 else None


def save_completion(args, result):
    registry = registry_for(getattr(args, "dashboard_baseline", None) or args.baseline)
    registry.mkdir(mode=0o700, parents=True, exist_ok=True)
    identity = sha256(str(args.proposal.resolve()).encode() + b"\0" + str(args.output.resolve()).encode())
    run_id = identity.hexdigest()[:32]
    target = registry / f"{run_id}.json"
    status = result["status"]
    now = datetime.now(timezone.utc).isoformat()
    record = {"id": run_id, "status": status, "finishedAt": now, "updatedAt": now,
              "failedSplit": result.get("failedSplit"), "failureReasons": result.get("failureReasons", []),
              "criteria": result.get("criteria", {}),
              "splits": {name: {**{k: group[k] for k in ("trials", "basePass", "candidatePass", "passed")},
                                "steps": group.get("steps", {})}
                         for name, group in result.get("splits", {}).items()},
              "pullRequest": result.get("pullRequest"), "publicationError": result.get("publicationError"),
              "candidateSha256": result.get("candidateSha256"), "arms": {}, "editor": None}
    record["regressionRechecks"] = {
        name: [{k: v for k, v in row.items() if k != "example"} for row in group["rechecks"]]
        for name, group in result.get("splits", {}).items() if "rechecks" in group
    }
    finished_times = []
    for name in ARMS:
        reused = getattr(args, "evaluation_baseline", None) if name == "evaluation-original" else None
        source = reused or args.output / name
        summary_path = source / "summary.json"
        if summary_path.is_file() and (source / "manifest.json").is_file():
            matrix = read_json(source / "matrix.json")
            summary = read_json(summary_path)["automaticImprovement"]
            if len(matrix) == summary["trials"]:
                record["arms"][name] = read_arm(source)
                if not reused:
                    finished_times.append(summary_path.stat().st_mtime)
    proposal_result = args.proposal / "result.json"
    rulebook = args.proposal / "candidate.md"
    if (status == "eligible" and record["candidateSha256"] and rulebook.is_file()
            and {"learning-candidate", "evaluation-candidate"} <= record["arms"].keys()):
        record["_candidateArtifacts"] = {
            "rulebook": os.path.relpath(rulebook.resolve(), registry.parent),
            "evaluation": os.path.relpath(args.output.resolve(), registry.parent),
        }
    if not finished_times and status in {"no_change", "no_editable_failures"} and proposal_result.is_file():
        finished_times.append(proposal_result.stat().st_mtime)
    if status != "error" and finished_times:
        record["finishedAt"] = datetime.fromtimestamp(max(finished_times), timezone.utc).isoformat()
    response = args.proposal / "response.json"
    if response.is_file():
        payload = read_json(response)
        choice = payload.get("data") or {}
        packet = read_json(args.proposal / "input.json")
        selected = packet.get("rules", {}).get(choice.get("rule_id"), {})
        tokens = _token_totals()
        add_usage(tokens, payload.get("usage"))
        record["editor"] = {k: choice.get(k) for k in
                            ("action", "reason", "rule_id", "after", "failure_ids", "success_ids")}
        record["editor"].update(
            section=selected.get("section", choice.get("section")), before=selected.get("text", choice.get("before")),
            model=payload.get("model"), effort=payload.get("effort"), tokens=tokens, error=payload.get("error"),
            input=packet,
            instructions=(args.proposal / "editor-instructions.txt").read_text(),
        )
    with (registry.parent / ".dashboard-rounds.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        previous = read_json(target) if target.exists() else {}
        if status == "error" and previous and previous["status"] != "error":
            return previous
        round_number = previous.get("round")
        if round_number is None:
            round_number = max((item.get("round") or 0 for directory in registry.parent.glob("dashboard-*")
                                for item in list_runs(directory)), default=0) + 1
        record["round"] = round_number
        if record["splits"]:
            record["baselineRound"] = _comparison_round(registry, record, read_json(args.baseline / "manifest.json"))
        if previous.get("candidateSha256") == record["candidateSha256"] and "diagnostics" in previous:
            record["diagnostics"] = previous["diagnostics"]
        if (previous.get("status") == status
                and previous.get("candidateSha256") in (None, record["candidateSha256"])):
            record["pullRequest"] = record["pullRequest"] or previous.get("pullRequest")
            if not finished_times:
                record["finishedAt"] = previous["finishedAt"]
        write_snapshot(target, record)
    return record


def save_diagnostic(registry, run_id, summary, *, candidate_hash):
    if not RUN_ID.fullmatch(run_id) or not CASES.fullmatch(summary["case"]):
        raise ValueError("Invalid dashboard run or question")
    target = registry / f"{run_id}.json"
    with (registry.parent / ".dashboard-rounds.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        run = read_json(target)
        if run["candidateSha256"] != candidate_hash:
            raise ValueError("Repeat comparison belongs to a different candidate")
        run.setdefault("diagnostics", {})[summary["case"]] = summary
        run["updatedAt"] = datetime.now(timezone.utc).isoformat()
        write_snapshot(target, run)


def list_runs(registry):
    headers = []
    for path in registry.glob("*.json"):
        if RUN_ID.fullmatch(path.stem):
            run = read_json(path)
            headers.append({k: run.get(k) for k in ("id", "finishedAt", "updatedAt", "status", "round", "failedSplit")})
    return sorted(headers, key=lambda row: row["finishedAt"], reverse=True)


def run_details(registry, run_id):
    if not RUN_ID.fullmatch(run_id):
        raise FileNotFoundError
    record = read_json(registry / f"{run_id}.json")
    record.pop("_candidateArtifacts", None)
    if "baselineRound" not in record and record.get("round"):
        record["baselineRound"] = _comparison_round(registry, record)
    return record
