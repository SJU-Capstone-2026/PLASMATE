"""Run the V2 baseline or an improvement round against an isolated database copy."""

import argparse
import fcntl
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from uuid import uuid4

from . import automatic_improvement, flow_grader
from .run_flow import REPO
from .v2_harness import live_configuration

IMAGE = "postgres:18.6-alpine3.24"


def wait_until_ready(check, description, *, server=None):
    for _ in range(120):
        if server is not None and server.poll() is not None:
            raise RuntimeError(f"{description} 시작 실패")
        if check():
            return
        time.sleep(1)
    raise RuntimeError(f"{description} 준비 시간 초과")


def backend_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def backend_ready(url):
    try:
        with urllib.request.urlopen(url + "/api/health", timeout=2) as response:
            return response.status == 200
    except OSError:
        return False


def run_in_isolated_backend(logs, snapshot, command):
    python_env = {**os.environ, "PYTHONPATH": str(REPO / "agent/python/src"),
                  "PHOENIX_COLLECTOR_ENDPOINT": "", "PHOENIX_API_KEY": ""}
    docker = shutil.which("docker")
    if docker is None:
        raise RuntimeError("Docker 명령을 찾을 수 없어")
    if subprocess.run([docker, "info", "--format", "{{.ServerVersion}}"],
                      capture_output=True, timeout=15, check=False).returncode != 0:
        raise RuntimeError("Docker Desktop을 열고 실행 준비가 끝난 뒤 다시 시도해줘")

    java = shutil.which("java")
    if not java:
        raise RuntimeError("JDK 21 is required")
    backend = REPO / "backend"
    print("JDK 21로 평가용 백엔드를 빌드하고 있어.", flush=True)
    with (logs / "build.log").open("w") as build_log:
        subprocess.run([str(backend / "gradlew"), "--no-daemon", "--console=plain", "bootJar"],
                       cwd=backend, stdout=build_log, stderr=subprocess.STDOUT, check=True)
    jars = [path for path in (backend / "build/libs").glob("*.jar") if not path.name.endswith("-plain.jar")]
    if len(jars) != 1:
        raise RuntimeError("평가용 bootJar를 하나로 확인할 수 없어")
    subprocess.run([sys.executable, "-c",
                    'from kplasma_agent.v2.budget import _encoding; _encoding()'],
                   cwd=REPO / "agent/python", env=python_env, check=True)

    name = f"kplasma-luna-baseline-{uuid4().hex[:10]}"
    password = secrets.token_urlsafe(24)
    worker_token = secrets.token_urlsafe(32)
    database = None
    server = None
    try:
        print("동결 Run 묶음으로 별도 PostgreSQL을 준비하고 있어.", flush=True)
        with (logs / "postgres.log").open("w") as postgres_log:
            database = subprocess.check_output(
                [docker, "run", "-d", "--rm", "--name", name, "-p", "127.0.0.1::5432",
                 "-e", "POSTGRES_DB=kplasma", "-e", "POSTGRES_USER=kplasma", "-e", "POSTGRES_PASSWORD", IMAGE],
                text=True, stderr=postgres_log, env={**os.environ, "POSTGRES_PASSWORD": password},
            ).strip()
            wait_until_ready(lambda: subprocess.run(
                [docker, "exec", database, "pg_isready", "-h", "127.0.0.1", "-U", "kplasma", "-d", "kplasma"],
                capture_output=True, timeout=10, check=False,
            ).returncode == 0, "PostgreSQL")
            with (snapshot / "source.dump").open("rb") as dump:
                subprocess.run(
                    [docker, "exec", "-i", database, "pg_restore", "-U", "kplasma", "-d", "kplasma",
                     "--no-owner", "--no-privileges", "--exit-on-error"],
                    stdin=dump, stdout=postgres_log, stderr=subprocess.STDOUT, check=True,
                )
            # Reset stale requests only in the freshly restored evaluation copy.
            subprocess.run(
                [docker, "exec", database, "psql", "-U", "kplasma", "-d", "kplasma", "-v", "ON_ERROR_STOP=1", "-c",
                 ("UPDATE agent_request SET status='CANCELLED',stage='cancelled',lease_until=NULL "
                  "WHERE status IN ('QUEUED','RUNNING','NEEDS_INPUT')")],
                stdout=postgres_log, stderr=subprocess.STDOUT, check=True,
            )
        binding = subprocess.check_output([docker, "port", database, "5432/tcp"], text=True).strip()
        database_port = int(binding.removeprefix("127.0.0.1:"))
        port = backend_port()
        api = f"http://127.0.0.1:{port}"
        storage = shutil.copytree(snapshot / "storage", logs / "storage")
        connection = logs / "connection.json"
        connection.write_text(json.dumps({"api": api, "container": name, "workerToken": worker_token}))
        server_env = {
            **os.environ, "SERVER_ADDRESS": "127.0.0.1", "BACKEND_PORT": str(port),
            "DB_URL": f"jdbc:postgresql://127.0.0.1:{database_port}/kplasma",
            "POSTGRES_USER": "kplasma", "POSTGRES_PASSWORD": password, "KPLASMA_STORAGE_ROOT": str(storage),
            "AGENT_WORKER_TOKEN": worker_token, "AGENT_MODEL_TIMEOUT_SECONDS": "90",
        }
        with (logs / "backend.log").open("w") as backend_log:
            server = subprocess.Popen([java, "-jar", str(jars[0])], cwd=logs,
                                      env=server_env, stdout=backend_log, stderr=subprocess.STDOUT)
        wait_until_ready(lambda: backend_ready(api), "평가용 백엔드", server=server)
        subprocess.run([*command, "--connection", str(connection)], cwd=REPO / "agent/python",
                       env=python_env, check=True)
    finally:
        if server is not None and server.poll() is None:
            server.terminate()
            try:
                server.wait(timeout=10)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait()
        if database:
            subprocess.run([docker, "stop", database], capture_output=True, timeout=30, check=True)


def evaluator(args):
    common = ["--bundle", str(args.bundle), "--dataset", str(args.dataset), "--output", str(args.output)]
    prefix = [sys.executable, "-B", "-m"]
    if args.dashboard_baseline is None:
        command = [*prefix, "evals.run_flow", "--suite", "automatic-improvement", "--mode", "api",
                   "--split", "learning", *common]
        if args.live:
            command.extend(["--live", "--env-file", str(args.env_file)])
        return command
    command = [*prefix, "evals.validate_plan_proposal", *common,
               "--dashboard-baseline", str(args.dashboard_baseline), "--proposal", str(args.proposal),
               "--generate-if-missing", "--evaluate", "--env-file", str(args.env_file),
               "--min-learning-gain", "1", "--min-evaluation-gain", "1"]
    if args.max_followups is not None:
        command.extend(["--max-followups", str(args.max_followups)])
    if not args.publish:
        command.append("--no-publish")
    return command


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("bundle", "dataset", "output"):
        parser.add_argument(f"--{name}", type=lambda value: Path(value).expanduser().resolve(), required=True)
    for name in ("snapshot", "env-file", "dashboard-baseline", "proposal"):
        parser.add_argument(f"--{name}", type=lambda value: Path(value).expanduser().resolve())
    parser.add_argument("--live", action="store_true", help="Start the isolated stack and use real models")
    parser.add_argument("--max-followups", type=int, help="Limit additional proposals, zero for a single round")
    parser.add_argument("--publish", action=argparse.BooleanOptionalAction, default=True)
    args = parser.parse_args()
    if args.live and not (args.snapshot and args.env_file):
        parser.error("--live requires --snapshot and --env-file")
    if bool(args.dashboard_baseline) != bool(args.proposal):
        parser.error("Supply --dashboard-baseline and --proposal together")
    if args.dashboard_baseline and not args.live:
        parser.error("Proposal evaluation requires --live")
    if args.max_followups is not None and (not args.dashboard_baseline or args.max_followups < 0):
        parser.error("--max-followups requires a proposal and a nonnegative value")
    for target in (args.output, args.proposal):
        if target and any(target.is_relative_to(p) for p in (REPO, args.snapshot, args.dataset, args.bundle) if p):
            parser.error("Keep private outputs outside the repository and input directories")
    os.umask(0o077)
    command = evaluator(args)
    if not args.live:
        subprocess.run(command, cwd=REPO / "agent/python", check=True)
        return
    if not (args.snapshot / "source.dump").is_file() or not (args.snapshot / "storage").is_dir():
        parser.error("Expected source.dump and storage/ in the external snapshot")
    if args.dashboard_baseline is None and args.output.exists():
        parser.error("Baseline output already exists")
    flow_grader.configure(args.bundle)
    cases = automatic_improvement.load_sets(args.dataset, flow_grader.load_oracle())["learning"]
    _, settings = live_configuration("v2", args.env_file)
    profile = (settings.planner.model, settings.planner.reasoning_effort,
               settings.writer.model, settings.writer.reasoning_effort, settings.decisions_model)
    if profile != ("gpt-6-luna", "low", "gpt-6-luna", "low", "gpt-6-luna"):
        parser.error("Expected gpt-6-luna low and Luna Decisions")
    automatic_improvement.verify_graph_review(settings, cases)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with (args.output.parent / ".isolated-improvement.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        logs = Path(tempfile.mkdtemp(prefix="isolated-improvement-", dir=args.output.parent))
        print(f"비공개 실행 기록 {logs}", flush=True)
        run_in_isolated_backend(logs, args.snapshot, command)


if __name__ == "__main__":
    main()
