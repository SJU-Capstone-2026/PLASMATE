"""Prepare a private learning packet. --generate explicitly requests a single editor call."""

import argparse
from dataclasses import replace
import json
import os
from pathlib import Path

from kplasma_agent.config import Settings
from kplasma_agent.model_client import ModelClient, ModelError

from .plan_proposal import (
    EDITOR_INSTRUCTIONS, Proposal, apply_proposal, digest, load_candidate, prompt_diff, read_packet, read_rulebook,
)

EDITOR_MODEL = "gpt-6.2-sol"
EDITOR_EFFORT = "high"
EDITOR_MAX_OUTPUT_TOKENS = 6000


class ProposalModelClient(ModelClient):
    def _request(self, instructions, input_value, observation, **options):
        options["max_output_tokens"] = EDITOR_MAX_OUTPUT_TOKENS
        return super()._request(instructions, input_value, observation, **options)


def write_text(directory, name, value):
    with (directory / name).open("x", encoding="utf-8") as output:
        output.write(value)


def write_json(directory, name, value):
    write_text(directory, name, json.dumps(value, indent=2, ensure_ascii=False) + "\n")


def run(args):
    root = Path(__file__).resolve().parents[3]
    output = args.output.resolve()
    if (any(output.is_relative_to(p.resolve()) for p in (args.dataset, args.baseline))
            or (output.is_relative_to(root) and not output.is_relative_to(root / ".local")
                and not output.is_relative_to(root / "agent/python/.runtime"))):
        raise ValueError("Use a new private output directory outside source and evaluation inputs")
    book = read_rulebook(getattr(args, "baseline_rulebook", None))
    parent = getattr(args, "parent_proposal", None)
    feedback = getattr(args, "feedback", None)
    if parent:
        load_candidate(parent, book.render(), book=book)
        book = read_rulebook(parent / "candidate.md")
    prompt = book.render()
    packet, audit = read_packet(args.baseline, args.dataset, prompt, book=book, feedback=feedback)
    if parent:
        audit.update(parentProposal=os.path.relpath(parent.resolve(), output),
                     evidenceBaseline=os.path.relpath(args.baseline.resolve(), output))
    args.output.mkdir(mode=0o700, parents=True, exist_ok=False)
    write_json(args.output, "input.json", packet)
    write_text(args.output, "editor-instructions.txt", EDITOR_INSTRUCTIONS)
    write_json(args.output, "audit.json", {**audit, "editorInstructionsSha256": digest(EDITOR_INSTRUCTIONS.encode()),
                                          "inputSha256": digest((args.output / "input.json").read_bytes())})
    if not args.generate:
        return "prepared"

    if not packet["failures"]:
        write_json(args.output, "result.json", {"status": "no_editable_failures", "modelCalls": 0})
        return "no_editable_failures"
    settings = replace(Settings.from_env(args.env_file), model=args.model, reasoning_effort=args.effort)
    if not settings.api_key:
        raise ValueError("No API key configured for the proposal model")
    client = ProposalModelClient(settings)
    request = {"model": args.model, "effort": args.effort, "maxOutputTokens": EDITOR_MAX_OUTPUT_TOKENS}
    try:
        data, usage = client.generate(EDITOR_INSTRUCTIONS, packet, Proposal)
    except ModelError as error:
        write_json(args.output, "response.json", {**request, "error": error.code, "usage": error.usage})
        raise
    finally:
        if client.client:
            client.client.close()
    # Retain the response even when the proposed target/evidence fails validation.
    write_json(args.output, "response.json", {**request, "usage": usage, "data": data})
    proposal = Proposal.model_validate(data)
    candidate_book = apply_proposal(proposal, packet, book)
    result = {"status": proposal.action, "modelCalls": 1, "baseSha256": audit["planInstructionsSha256"]}
    if candidate_book is not None:
        candidate = candidate_book.render()
        write_text(args.output, "candidate.md", candidate_book.markdown)
        write_text(args.output, "candidate.txt", candidate)
        write_text(args.output, "candidate.diff", prompt_diff(prompt, candidate))
        result["candidateSha256"] = digest(candidate.encode())
    write_json(args.output, "result.json", result)
    return proposal.action


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, required=True, help="Completed real V2 learning run directory")
    parser.add_argument("--dataset", type=Path, required=True, help="Directory containing the frozen learning.json")
    parser.add_argument("--output", type=Path, required=True, help="New private local directory")
    parser.add_argument("--generate", action="store_true", help="Request one proposal from the configured API")
    parser.add_argument("--env-file", type=Path)
    parser.add_argument("--model", default=EDITOR_MODEL)
    parser.add_argument("--effort", default=EDITOR_EFFORT)
    args = parser.parse_args()
    os.umask(0o077)
    print(run(args))


if __name__ == "__main__":
    main()
