"""Promote Qwen4 in the published acceptance sidecar and rerun the DOCX check."""

import argparse
from datetime import datetime
import fcntl
import json
import os
from pathlib import Path
import socket
import subprocess
import sys

from site_config import GATEWAY
from apply_published_rag import command, create_arguments, inspect, wait_ready
from check_published_rag import DeploymentMismatch, ORCH, PROXY, load_source, verify
from inspect_qwen4_route import diagnose


KEY = "ia-orch-docs-qwen4-upstream"
CONFIG_DIR = Path("/etc/ia-orch-docs")
CONFIG_TARGET = "/app/acceptance-litellm.yaml"
RENDER = """
import json
import sys
import yaml

request = json.load(sys.stdin)
config = yaml.safe_load(request["config"])
models = config["model_list"]
primary, = [m for m in models if m["model_name"] == "docs-default"]
if not {"qwen-local", "docs-embedding"}.issubset({m["model_name"] for m in models}):
    sys.exit("Missing acceptance routes")
fallbacks = config.get("router_settings", {}).get("fallbacks", [])
if not any("qwen-local" in item.get("docs-default", []) for item in fallbacks):
    sys.exit("Missing Qwen3.6 fallback")
params = primary["litellm_params"]
if not params["api_base"].startswith("http://127.0.0.1:1/"):
    sys.exit("Expected the deliberately unavailable acceptance primary")
params.update(
    model="openai/docs-default",
    api_base=request["gateway"] + "/v1",
    api_key="os.environ/IA_QWEN4_GATEWAY_KEY",
    timeout=120,
)
primary.setdefault("model_info", {})["id"] = "acceptance-qwen4"
json.dump(config, sys.stdout, ensure_ascii=False, indent=2)
"""

PROBE = r"""
import json
import os
import sys
import time

import httpx

body = {
    "model": "docs-default",
    "messages": [{"role": "user", "content": "Верни JSON с полем answer и значением OK."}],
    "response_format": {
        "type": "json_schema",
        "json_schema": {
            "name": "smoke", "strict": True,
            "schema": {
                "type": "object",
                "properties": {"answer": {"type": "string", "enum": ["OK"]}},
                "required": ["answer"], "additionalProperties": False,
            },
        },
    },
    "temperature": 0, "max_tokens": 4096, "stream": False,
}
base = os.environ["ORCH_LITELLM_URL"].rstrip("/") + "/"
headers = {"Authorization": "Bearer " + os.environ["ORCH_LITELLM_KEY"]}
with httpx.Client(base_url=base, headers=headers, trust_env=False, timeout=5) as client:
    deadline = time.monotonic() + 60
    while True:
        try:
            health = client.get("models")
            if health.status_code == 200 and "docs-default" in {m["id"] for m in health.json()["data"]}:
                break
        except (httpx.HTTPError, ValueError, KeyError):
            pass
        if time.monotonic() >= deadline:
            print("FAIL: sidecar model list did not become ready")
            sys.exit(0)
        time.sleep(2)

    try:
        response = client.post("chat/completions", json=body, timeout=220)
        model_id = response.headers.get("x-litellm-model-id")
        fallbacks = response.headers.get("x-litellm-attempted-fallbacks")
        print(f"Test LiteLLM: HTTP {response.status_code}, deployment={model_id}, fallbacks={fallbacks}")
        response.raise_for_status()
        choice = response.json()["choices"][0]
        if (model_id != "acceptance-qwen4" or fallbacks not in (None, "0")
                or choice["finish_reason"] != "stop"
                or json.loads(choice["message"]["content"]) != {"answer": "OK"}):
            raise ValueError("unexpected deployment or response")
    except (httpx.HTTPError, ValueError, KeyError, TypeError, IndexError) as error:
        print(f"FAIL: primary generation check ({type(error).__name__})")
    else:
        print("PASS: acceptance-qwen4, JSON Schema")
"""


def stage_arguments(item, stage_name):
    name = item["Name"]
    original = item["Config"].get("CreateCommand") or []
    names = []
    for index, arg in enumerate(original):
        if arg == "--name" and index + 1 < len(original):
            names.append(original[index + 1])
        elif arg.startswith("--name="):
            names.append(arg.partition("=")[2])
    if len(names) != 1 or not (names[0] == name or names[0].startswith(f"{name}-rag-")):
        raise RuntimeError(f"{name}: unexpected container name in the creation command")
    # Podman rename changes the current name while CreateCommand keeps the
    # staging name from the initial creation.
    return create_arguments({**item, "Name": names[0]}, stage_name)


def apply(document, image):
    load_source(document)
    command("secret", "exists", KEY)
    pod_id = command("pod", "inspect", "--format", "{{.Id}}", "ia-docs-acceptance")
    current = inspect(PROXY)
    orch = inspect(ORCH)
    if any(item.get("Pod") != pod_id or not item["State"]["Running"] for item in (current, orch)):
        raise RuntimeError("Expected both running containers in ia-docs-acceptance")
    for item in (current, orch):
        if item["HostConfig"].get("AutoRemove") or (
            item["Config"].get("Labels") or {}
        ).get("PODMAN_SYSTEMD_UNIT"):
            raise RuntimeError(f"{item['Name']}: expected a manually managed container without auto-remove")
    image_id = command("image", "inspect", "--format", "{{.Id}}", image).removeprefix("sha256:")
    if image_id == orch["Image"].removeprefix("sha256:"):
        raise RuntimeError("The new image is already running")

    source, = [Path(m["Source"]) for m in current["Mounts"] if m["Destination"] == CONFIG_TARGET]
    if source.parent != CONFIG_DIR or not source.name.startswith("acceptance-litellm.rag-"):
        raise RuntimeError("Expected the active acceptance RAG configuration")
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    target = source.with_name(f"acceptance-litellm.rag-qwen4-{stamp}.yaml")
    backup = {name: f"{name}-before-qwen4-{stamp}" for name in (PROXY, ORCH)}
    args = stage_arguments(current, f"{PROXY}-qwen4-{stamp}")
    indexes = [i for i, arg in enumerate(args) if any(part in arg for part in (
        str(source) + ":", "source=" + str(source) + ",", "src=" + str(source) + ",",
    ))]
    if len(indexes) != 1:
        raise RuntimeError("Cannot identify the sidecar configuration mount in its creation command")
    index = indexes[0]
    args[index] = args[index].replace(str(source), str(target), 1)
    args = ["--secret", f"{KEY},type=env,target=IA_QWEN4_GATEWAY_KEY", *args]

    orch_args = stage_arguments(orch, f"{ORCH}-qwen4-{stamp}")
    old_image = {
        os.getenv("ORCH_ACCEPTANCE_BASE_IMAGE"), orch.get("ImageName"), orch["Config"].get("Image"),
        orch["Image"], "sha256:" + orch["Image"].removeprefix("sha256:"),
    }
    indexes = [i for i, arg in enumerate(orch_args) if arg in old_image]
    if len(indexes) != 1:
        raise RuntimeError("Cannot identify the previous orchestrator image in its creation command")
    orch_args[indexes[0]] = image_id

    contents = command(
        "exec", "-i", PROXY, "/app/.venv/bin/python", "-c", RENDER,
        data=json.dumps({"config": source.read_text(encoding="utf-8"), "gateway": GATEWAY}),
    )
    json.loads(contents)
    original = source.stat()
    candidates, stopped, renamed = {}, set(), set()
    created = False
    try:
        fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        created = True
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            file.write(contents + "\n")
            os.fchown(file.fileno(), original.st_uid, original.st_gid)
            os.fchmod(file.fileno(), original.st_mode & 0o777)
        for name, create, expected_image in (
            (PROXY, args, current["Image"].removeprefix("sha256:")),
            (ORCH, orch_args, image_id),
        ):
            candidates[name] = command("create", *create)
            staged = inspect(candidates[name])
            if staged.get("Pod") != pod_id or staged["Image"].removeprefix("sha256:") != expected_image:
                raise RuntimeError(f"{name}: staged image or pod differs")
        for name in (ORCH, PROXY):
            command("stop", name)
            stopped.add(name)
            command("rename", name, backup[name])
            renamed.add(name)
        for name in (PROXY, ORCH):
            command("rename", candidates[name], name)
            command("start", name)
        wait_ready()
        result = command("exec", ORCH, "python", "-c", PROBE, timeout=300)
        print(result, flush=True)
        if not result.endswith("PASS: acceptance-qwen4, JSON Schema"):
            raise RuntimeError("Qwen4 primary check failed")
        try:
            verify(document, expected_deployment="acceptance-qwen4")
        except DeploymentMismatch as error:
            print(error, flush=True)
            if not diagnose(error.run_id):
                raise
            print("Primary replay succeeded; repeating published API acceptance once", flush=True)
            verify(document, expected_deployment="acceptance-qwen4")
    except (Exception, KeyboardInterrupt, SystemExit):
        errors = []
        for name in (ORCH, PROXY):
            if name in candidates:
                try:
                    command("rm", "-f", candidates[name])
                except Exception:
                    errors.append(f"remove staged {name}")
        for name in (PROXY, ORCH):
            try:
                if name in renamed:
                    command("rename", backup[name], name)
                if name in stopped:
                    command("start", name)
            except Exception:
                errors.append(f"restore {name}")
        if created and not errors:
            target.unlink()
        if errors:
            print("Rollback requires attention: " + ", ".join(errors), file=sys.stderr)
        elif stopped:
            print("Rollback: previous containers restarted", file=sys.stderr)
        raise
    print(f"PASS: active configuration {target}")
    print("Stopped rollback containers: " + ", ".join(backup.values()))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("document", type=Path)
    parser.add_argument("--orch-image", required=True, help="Local 0.1.1 image tag or ID")
    args = parser.parse_args()
    if os.geteuid() != 0 or socket.gethostname().split(".")[0] != "ai-orch-01":
        sys.exit("Run this on ai-orch-01 as root")
    try:
        with open("/run/lock/ia-docs-rag-deploy.lock", "a", encoding="utf-8") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            apply(args.document, args.orch_image)
    except subprocess.TimeoutExpired as error:
        sys.exit(f"Podman operation timed out after {error.timeout} seconds")
    except (OSError, RuntimeError, ValueError) as error:
        sys.exit(str(error))
