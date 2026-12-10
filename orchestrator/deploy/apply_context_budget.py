"""Apply measured context limits to the running Qwen4 acceptance orchestrator."""

import argparse
from datetime import datetime
import fcntl
import json
import os
from pathlib import Path
import socket
import subprocess
import sys

from apply_published_rag import command, inspect, stage_arguments, wait_ready
from check_published_rag import ORCH, load_source, verify


def configured_budget(container, reserve):
    values = dict(entry.split("=", 1) for entry in container["Config"]["Env"] if "=" in entry)
    # The current image's documented default is 2048 when no override is set.
    output = int(values.get("ORCH_OUTPUT_TOKENS", "2048"))
    budget = min(8192, reserve) - output - 512
    if budget <= 0:
        raise ValueError(f"Reserve context {reserve} cannot accommodate output={output}, margin=512 and input")
    return budget, {
        "ORCH_DEFAULT_CONTEXT_TOKENS": "8192",
        "ORCH_RESERVE_CONTEXT_TOKENS": str(reserve),
    }


def apply(document, reserve):
    load_source(document)
    if reserve < 2048:
        raise ValueError("Measured reserve context must be at least 2048 tokens")

    current = inspect(ORCH)
    pod_id = command("pod", "inspect", "--format", "{{.Id}}", "ia-docs-acceptance")
    if (current.get("Pod") != pod_id or not current["State"]["Running"]
            or current["HostConfig"].get("AutoRemove")
            or (current["Config"].get("Labels") or {}).get("PODMAN_SYSTEMD_UNIT")):
        raise RuntimeError("Expected the manually managed running orchestrator in ia-docs-acceptance")
    budget, overrides = configured_budget(current, reserve)
    print(f"Input budget: {budget} tokens; Qwen4=8192, measured reserve={reserve}", flush=True)

    def has_settings(container):
        return all(f"{key}={value}" in container["Config"]["Env"] for key, value in overrides.items())

    if has_settings(current):
        verify(document, expected_deployment="acceptance-qwen4")
        return

    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    backup = f"{ORCH}-before-context-{stamp}"
    arguments = stage_arguments(current, f"{ORCH}-context-{stamp}", env=overrides)
    candidate = command("create", *arguments)
    stopped = renamed = False
    try:
        staged = inspect(candidate)
        if (staged.get("Pod"), staged["Image"]) != (pod_id, current["Image"]) or not has_settings(staged):
            raise RuntimeError("Staged container does not match the running image, pod and context limits")
        command("stop", ORCH)
        stopped = True
        command("rename", ORCH, backup)
        renamed = True
        command("rename", candidate, ORCH)
        command("start", ORCH)
        wait_ready()
        verify(document, expected_deployment="acceptance-qwen4")
    except (Exception, KeyboardInterrupt, SystemExit):
        try:
            command("rm", "-f", candidate)
            if renamed:
                command("rename", backup, ORCH)
            if stopped:
                command("start", ORCH)
                print("Rollback: previous orchestrator restarted", file=sys.stderr)
        except Exception as error:
            print(f"Rollback requires attention: {error}", file=sys.stderr)
        raise
    print(f"Stopped rollback container: {backup}", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("document", type=Path)
    parser.add_argument("--reserve-context", required=True, type=int, help="Ollama /api/ps context_length")
    args = parser.parse_args()
    if os.geteuid() != 0 or socket.gethostname().split(".")[0] != "ai-orch-01":
        sys.exit("Run this on ai-orch-01 as root")
    try:
        with open("/run/lock/ia-docs-rag-deploy.lock", "a", encoding="utf-8") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            apply(args.document, args.reserve_context)
    except subprocess.TimeoutExpired as error:
        sys.exit(f"Podman operation timed out after {error.timeout} seconds")
    except (OSError, RuntimeError, ValueError) as error:
        sys.exit(str(error))
