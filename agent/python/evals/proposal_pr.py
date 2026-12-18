"""Publish only the verified plan-instruction edit and aggregate scores as a draft PR."""

import ast
import base64
import os
import re
import subprocess
from urllib.parse import quote

from kplasma_agent.v2.plan_instruction_source import PlanRulebook

from .plan_proposal import digest

GATEWAY = "agent/python/src/kplasma_agent/v2/model_gateway.py"
RULEBOOK = "agent/python/src/kplasma_agent/v2/plan_instructions.md"
RULEBOOK_LOADER = "agent/python/src/kplasma_agent/v2/plan_instruction_source.py"


def github_token(repo):
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if token:
        return token
    try:
        result = subprocess.run(
            ["git", "credential", "fill"], input=f"url=https://github.com/{repo}.git\n\n",
            text=True, capture_output=True, timeout=10, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
    except (OSError, subprocess.TimeoutExpired):
        result = None
    if result and result.returncode == 0:
        fields = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
        if fields.get("protocol") == "https" and fields.get("host") == "github.com" and fields.get("password"):
            return fields["password"]
    raise ValueError("GitHub publishing requires a configured Git credential, GH_TOKEN or GITHUB_TOKEN")


def plan_literal(tree):
    matches = [node.value for node in tree.body if isinstance(node, ast.Assign)
               and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)
               and node.targets[0].id == "PLAN_INSTRUCTIONS"]
    if len(matches) != 1 or not isinstance(matches[0], ast.Constant) or not isinstance(matches[0].value, str):
        raise ValueError("Remote gateway must contain one plan instruction literal")
    return matches[0]


def replace_prompt_literal(source, baseline, candidate):
    tree = ast.parse(source)
    literal = plan_literal(tree)
    if literal.value != baseline:
        raise ValueError("Remote source does not contain the evaluated baseline prompt")
    lines = source.encode().splitlines(keepends=True)
    start = sum(map(len, lines[:literal.lineno - 1])) + literal.col_offset
    end = sum(map(len, lines[:literal.end_lineno - 1])) + literal.end_col_offset
    escaped = candidate.replace("\\", "\\\\").replace("\r", "\\r").replace("\0", "\\x00")
    escaped = re.sub(r'("{3,}|"+$)', lambda m: '\\"' * len(m[0]), escaped)
    replacement = ('"""' + escaped + '"""').encode()
    updated = (source.encode()[:start] + replacement + source.encode()[end:]).decode()
    literal.value = candidate
    if ast.dump(tree) != ast.dump(ast.parse(updated)):
        raise ValueError("The proposed source changes more than the instruction literal")
    return updated


def inline_predecessor(api, repo, base, number, main_sha, main_source, original, original_gateway_hash):
    previous = api("GET", f"pulls/{number}")

    def same_repo(ref):
        return (ref.get("repo") or {}).get("full_name", "").casefold() == repo.casefold()

    if not (same_repo(previous["head"]) and same_repo(previous["base"]) and previous["base"]["ref"] == base
            and (previous["state"] == "open" or previous["merged"]) and previous["changed_files"] == 1):
        raise ValueError("Predecessor PR must contain only the preceding plan prompt change")
    if [file["filename"] for file in api("GET", f"pulls/{number}/files")] != [GATEWAY]:
        raise ValueError("Unexpected file in predecessor PR")
    head = previous["head"]["sha"]

    def gateway_at(ref):
        return base64.b64decode(api("GET", f"contents/{GATEWAY}", params={"ref": ref})["content"])

    prior_source = gateway_at(head)
    if digest(main_source) == original_gateway_hash:
        trusted_gateway = main_source
    else:
        parents = api("GET", f"git/commits/{head}")["parents"]
        if len(parents) != 1:
            raise ValueError("Predecessor head must have a single parent")
        trusted_gateway = gateway_at(parents[0]["sha"])
    if digest(trusted_gateway) != original_gateway_hash:
        raise ValueError("Predecessor prompt was not based on the verified gateway")
    previous_prompt = plan_literal(ast.parse(trusted_gateway.decode())).value
    if prior_source != replace_prompt_literal(trusted_gateway.decode(), previous_prompt, original).encode():
        raise ValueError("Predecessor head differs from the evaluated baseline prompt")
    if main_source == prior_source:
        return main_sha, prior_source
    if main_source != trusted_gateway or previous["state"] != "open":
        raise ValueError("Main does not contain the verified predecessor prompt")
    return head, prior_source


def publish(client, repo, base, original, candidate, source_hash, aggregates, *, round_number, rule_edit=None,
            legacy_gateway_hash=None, parent_pr=None):
    def api(method, path, **options):
        response = client.request(method, f"/repos/{repo}/{path}", **options)
        response.raise_for_status()
        return response.json()

    base_sha = api("GET", f"git/ref/heads/{quote(base, safe='/')}")["object"]["sha"]
    commit_parent = base_sha
    source = base64.b64decode(api("GET", f"contents/{GATEWAY}", params={"ref": base_sha})["content"])
    remote_hash = digest(source)
    legacy_layout = rule_edit is not None and remote_hash == legacy_gateway_hash
    if rule_edit is not None and parent_pr is not None and legacy_gateway_hash and remote_hash != source_hash:
        commit_parent, source = inline_predecessor(api, repo, base, parent_pr, base_sha, source, original,
                                                   legacy_gateway_hash)
        legacy_layout = True
    elif remote_hash != source_hash and not legacy_layout:
        raise ValueError("Remote gateway has changed since evaluation")
    path = GATEWAY
    description = "일반 V2의 계획 지시문 한 문단을 수정합니다."
    if rule_edit is None:
        updated = replace_prompt_literal(source.decode(), original, candidate)
    else:
        rule_ids, original_markdown, candidate_markdown, loader_hash = rule_edit
        if isinstance(rule_ids, str):
            rule_ids = (rule_ids,)
        book, revised = PlanRulebook(original_markdown), PlanRulebook(candidate_markdown)
        applied = book
        for rule_id in rule_ids:
            applied = applied.replace(rule_id, revised.rules[rule_id].text)
        if (not rule_ids or book.render() != original or revised.render() != candidate
                or applied.markdown != revised.markdown):
            raise ValueError("The candidate must modify exactly the selected Markdown rules")
        description = "일반 V2의 계획 지시문 규칙 " + ", ".join(f"`{rule_id}`" for rule_id in rule_ids) + "을 수정합니다."
        if legacy_layout:
            updated = replace_prompt_literal(source.decode(), original, candidate)
        else:
            path = RULEBOOK
            loader = base64.b64decode(api("GET", f"contents/{RULEBOOK_LOADER}", params={"ref": base_sha})["content"])
            if digest(loader) != loader_hash:
                raise ValueError("Remote rulebook loader differs from the evaluated source")
            remote = base64.b64decode(api("GET", f"contents/{path}", params={"ref": base_sha})["content"])
            if remote != original_markdown.encode():
                raise ValueError("Remote rulebook differs from the evaluated source")
            updated = revised.markdown
    branch = f"feat/plan-prompt-{commit_parent[:10]}-{digest(candidate.encode())[:12]}"
    root_tree = api("GET", f"git/commits/{commit_parent}")["tree"]["sha"]
    tree = api("POST", "git/trees", json={"base_tree": root_tree, "tree": [
        {"path": path, "mode": "100644", "type": "blob", "content": updated}]})["sha"]
    ref_path = f"/repos/{repo}/git/ref/heads/{branch}"
    ref = client.get(ref_path)
    if ref.status_code == 404:
        commit = api("POST", "git/commits", json={"message": "feat(agent): 검증된 V2 계획 지시문 적용",
                                                   "tree": tree, "parents": [commit_parent]})
        created = client.post(f"/repos/{repo}/git/refs", json={"ref": f"refs/heads/{branch}", "sha": commit["sha"]})
        if created.status_code != 422:  # A concurrent run may already own the same deterministic ref.
            created.raise_for_status()
        ref = client.get(ref_path)
    ref.raise_for_status()
    head = api("GET", "git/commits/" + ref.json()["object"]["sha"])
    if head["tree"]["sha"] != tree or [p["sha"] for p in head["parents"]] != [commit_parent]:
        raise ValueError("Existing proposal branch has different changes")
    selector = {"state": "all", "base": base, "head": f"{repo.split('/')[0]}:{branch}"}
    existing = api("GET", "pulls", params=selector)
    if existing:
        return existing[0]["html_url"]
    body = (description + " 표는 동일 문항에서 재계획 전 최초 계획의 통과 건수입니다.\n\n"
            "| 분할 | 문항 | 기존 | 수정 | 실패→통과 | 통과→실패 |\n|---|---:|---:|---:|---:|---:|\n"
            + "\n".join(f"| {name} | {g['trials']} | {g['basePass']} | {g['candidatePass']} | "
                        f"{len(g['improved'])} | {len(g['regressed'])} |" for name, g in aggregates.items()))
    if commit_parent != base_sha:
        body += f"\n\n평가 기준은 #{parent_pr}의 지시문입니다. main 대상 diff에는 이전 회차와 이번 회차가 함께 표시됩니다."
    response = client.post(f"/repos/{repo}/pulls", json={"title": f"에이전트 자동개선 {round_number}회",
                                                         "body": body, "head": branch, "base": base, "draft": True})
    if response.status_code == 422:
        existing = api("GET", "pulls", params=selector)
        if existing:
            return existing[0]["html_url"]
    response.raise_for_status()
    return response.json()["html_url"]
