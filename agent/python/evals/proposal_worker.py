"""Dedicated evaluation process: bind the reviewed candidate to both initial and revised plans."""

import argparse
import json
import logging
import os
from pathlib import Path
from time import perf_counter

from kplasma_agent import tracing, worker
from kplasma_agent.config import Settings
from kplasma_agent.graphs import v2
from kplasma_agent.model_client import ModelError
from kplasma_agent.v2 import model_gateway
from kplasma_agent.v2.executor import SequentialExecutor

from .plan_proposal import digest, load_candidate, read_rulebook


class CandidateGateway(model_gateway.V2ModelGateway):
    def submit_plan(self, context):
        fingerprint = digest(model_gateway.PLAN_INSTRUCTIONS.encode())
        try:
            data, usage = super().submit_plan(context)
        except (ModelError, ValueError, TypeError) as error:
            error.usage = {**(getattr(error, "usage", None) or {}), "planInstructionsSha256": fingerprint}
            raise
        return data, {**(usage or {}), "planInstructionsSha256": fingerprint}


def timed_executor(ledger):
    class TimedExecutor(SequentialExecutor):
        def _calculate(self, execution, step, inputs, defaulted):
            start = perf_counter()
            try:
                return super()._calculate(execution, step, inputs, defaulted)
            finally:
                event = {"id": execution, "milliseconds": (perf_counter() - start) * 1000}
                try:
                    with ledger.open("a", encoding="utf-8") as file:
                        file.write(json.dumps(event) + "\n")
                except OSError:
                    logging.getLogger(__name__).warning("Could not log step timing")

    return TimedExecutor


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--proposal", type=Path)
    parser.add_argument("--baseline-rulebook", type=Path)
    parser.add_argument("--sha256")
    parser.add_argument("--receipt", type=Path)
    parser.add_argument("--timings", type=Path)
    parser.add_argument("--env-file", type=Path)
    args = parser.parse_args()
    if args.proposal or args.baseline_rulebook or args.sha256 or args.receipt:
        if not args.sha256 or not args.receipt:
            parser.error("Binding a prompt requires --sha256 and --receipt")
        book = read_rulebook(args.baseline_rulebook)
        candidate = book.render()
        if args.proposal:
            candidate = load_candidate(args.proposal, candidate, book=book)
        actual = digest(candidate.encode())
        if args.sha256 != actual:
            raise ValueError("Evaluator and worker prompt hashes differ")
        # submit_plan reads this module binding on every invocation in this process.
        model_gateway.PLAN_INSTRUCTIONS = candidate
        worker.V2ModelGateway = CandidateGateway
        pending = args.receipt.with_suffix(".tmp")
        with pending.open("x") as output:
            json.dump({"pid": os.getpid(), "sha256": actual}, output)
        pending.replace(args.receipt)
    if args.timings:
        v2.SequentialExecutor = timed_executor(args.timings)
    try:
        worker.serve(Settings.from_env(args.env_file))
    finally:
        tracing.shutdown()


if __name__ == "__main__":
    main()
