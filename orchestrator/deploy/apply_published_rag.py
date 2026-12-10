"""Apply the accepted RAG settings and verify the host-published API on ai-orch-01."""

import argparse
import datetime
import fcntl
import json
import os
from pathlib import Path
import socket
import stat
import subprocess
import sys
import time
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener

from site_config import GATEWAY
from check_published_rag import BASE_URL, COLLECTION, ORCH, PROXY, verify, load_source
from index_rag_acceptance import NO_SOURCE_QUERY, secret


CONFIG = Path("/etc/ia-orch-docs/acceptance-litellm.yaml")
RAG_SECRET = "ia-orch-docs-rag-upstream"
ORCH_ENV = {
    "ORCH_COLLECTION": COLLECTION,
    "ORCH_EMBEDDING_ALIAS": "docs-embedding",
    "ORCH_MIN_SCORE": "0.5",
    "ORCH_OUTPUT_TOKENS": "4096",
    "ORCH_DEFAULT_CONTEXT_TOKENS": "8192",
    "ORCH_SETUP_SCHEMA": "false",
}

RENDER_CONFIG = """
import json
import sys
import yaml

request = json.load(sys.stdin)
config = yaml.safe_load(request["config"])
models = config["model_list"]
names = {model["model_name"] for model in models}
if not {"docs-default", "qwen-local"}.issubset(names) or "docs-embedding" in names:
    raise SystemExit("Unexpected acceptance model list")
models.append({
    "model_name": "docs-embedding",
    "litellm_params": {
        "model": "openai/docs-embedding",
        "api_base": request["gateway"] + "/v1",
        "api_key": "os.environ/IA_RAG_EMBEDDING_KEY",
    },
    "model_info": {"mode": "embedding"},
})
json.dump(config, sys.stdout, ensure_ascii=False, indent=2)
"""


PROBE_EMBEDDINGS = r"""
import json
import math
import os
import ssl
import sys
import time
from urllib.parse import urlsplit

import httpx

request = json.load(sys.stdin)
ca = ssl.create_default_context(cafile=os.environ.get("ORCH_CA_FILE"))
body = {"model": "docs-embedding", "input": request["question"]}
sidecar = os.environ["ORCH_LITELLM_URL"].rstrip("/") + "/embeddings"
gateway = request["gateway"] + "/v1/embeddings"


def probe(client, url, key):
    try:
        response = client.post(url, json=body, headers={"Authorization": "Bearer " + key})
    except httpx.HTTPError as error:
        cause = error
        labels = {type(error).__name__}
        while cause.__cause__ is not None:
            cause = cause.__cause__
            labels.add(type(cause).__name__)
        return False, True, "/".join(sorted(labels))
    if response.status_code != 200:
        try:
            error = response.json().get("error") or {}
            message = str(error.get("message", "")).lower()
        except (ValueError, AttributeError):
            message = ""
        hints = {
            "certificate": ("certificate", "ssl"),
            "dns": ("name resolution", "name or service not known"),
            "authentication": ("api key", "unauthorized", "authentication"),
            "model": ("model not found", "invalid model", "model group"),
            "transport": ("connection error", "connecterror", "connection refused"),
        }
        flags = [label for label, needles in hints.items() if any(term in message for term in needles)]
        info = f"HTTP {response.status_code}"
        if flags:
            info += " (" + ", ".join(flags) + ")"
        return False, response.status_code in {429, 500, 502, 503, 504}, info
    try:
        vector = response.json()["data"][0]["embedding"]
    except (ValueError, KeyError, TypeError, IndexError):
        return False, False, "HTTP 200, no embedding in response"
    if not isinstance(vector, list):
        return False, False, f"HTTP 200, embedding type={type(vector).__name__}"
    ok = len(vector) == 1024 and all(type(x) in (float, int) and math.isfinite(x) for x in vector)
    return ok, False, f"HTTP 200, vector length={len(vector)}, numeric={ok}"


with httpx.Client(verify=ca, trust_env=False, timeout=httpx.Timeout(12, connect=3)) as client:
    until = time.monotonic() + 55
    while True:
        ok, retry, info = probe(client, sidecar, os.environ["ORCH_LITELLM_KEY"])
        if ok or not retry or time.monotonic() >= until:
            break
        time.sleep(2)
    print(f"Test LiteLLM {urlsplit(sidecar).path}: {info}", flush=True)
    if not ok:
        _, _, direct = probe(client, gateway, request["gateway_key"])
        print(f"Main LiteLLM {urlsplit(gateway).path}: {direct}", flush=True)
    print("READY" if ok else "NOT_READY", flush=True)
"""


def command(action, *args, data=None, timeout=90):
    result = subprocess.run(
        ["podman", action, *args], input=data, text=True, capture_output=True, timeout=timeout,
    )
    if result.returncode:
        # Podman arguments and process output can include credentials.
        raise RuntimeError(f"podman {action} failed (exit {result.returncode})")
    return result.stdout.strip()


def inspect(name):
    return json.loads(command("inspect", "--type", "container", name))[0]


def create_arguments(item, stage_name, *, env=None, new_config=None):
    original = item["Config"].get("CreateCommand") or []
    if len(original) < 3 or Path(original[0]).name != "podman" or original[1] not in ("run", "create"):
        raise RuntimeError(f"{item['Name']}: unsupported creation command")

    args = []
    remaining = iter(original[2:])
    renamed = 0
    remounted = 0
    env = env or {}
    for arg in remaining:
        if arg in {"-d", "--detach", "--detach=true", "--detach=false", "--replace", "--replace=true",
                   "--replace=false"} or arg.startswith("--pull="):
            continue
        if arg == "--pull":
            next(remaining)
            continue
        if arg in {"--name", "-e", "--env"}:
            value = next(remaining)
            if arg == "--name" and value == item["Name"]:
                value = stage_name
                renamed += 1
            if arg in {"-e", "--env"} and value.partition("=")[0] in env:
                continue
            args.extend((arg, value))
            continue
        if arg == f"--name={item['Name']}":
            arg = f"--name={stage_name}"
            renamed += 1
        if any(arg == f"--env={key}" or arg.startswith(f"--env={key}=")
               or arg.startswith(f"-e{key}=") for key in env):
            continue
        if new_config is not None:
            marker = str(CONFIG)
            if any(fragment in arg for fragment in (
                marker + ":", "source=" + marker + ",", "src=" + marker + ",",
            )):
                arg = arg.replace(marker, str(new_config), 1)
                remounted += 1
        args.append(arg)

    if renamed != 1 or (new_config is not None and remounted != 1):
        raise RuntimeError(f"{item['Name']}: cannot uniquely identify name or configuration mount")
    options = ["--pull=never"]
    for key, value in env.items():
        options.extend(("--env", f"{key}={value}"))
    if new_config is not None:
        options.extend(("--secret", f"{RAG_SECRET},type=env,target=IA_RAG_EMBEDDING_KEY"))
    return [*options, *args]


def stage_arguments(item, stage_name, *, env=None):
    name = item["Name"]
    original = item["Config"].get("CreateCommand") or []
    names = []
    for index, arg in enumerate(original):
        if arg == "--name" and index + 1 < len(original):
            names.append(original[index + 1])
        elif arg.startswith("--name="):
            names.append(arg.partition("=")[2])
    staging_prefixes = tuple(f"{name}-{purpose}-" for purpose in ("rag", "qwen4", "context"))
    if len(names) != 1 or not (names[0] == name or names[0].startswith(staging_prefixes)):
        raise RuntimeError(f"{name}: unexpected container name in the creation command")
    # Podman rename changes the current name while CreateCommand keeps the
    # staging name from the initial creation.
    return create_arguments({**item, "Name": names[0]}, stage_name, env=env)

def wait_ready():
    http = build_opener(ProxyHandler({}))
    until = time.monotonic() + 60
    while time.monotonic() < until:
        try:
            with http.open(BASE_URL + "/health", timeout=2) as response:
                if json.load(response).get("service") == "docs-orchestrator":
                    return
        except (URLError, TimeoutError, ValueError):
            pass
        time.sleep(2)
    raise RuntimeError("published orchestrator did not become ready within 60 seconds")


def apply(document):
    load_source(document)
    probe_input = json.dumps({
        "question": NO_SOURCE_QUERY, "gateway_key": secret(RAG_SECRET), "gateway": GATEWAY,
    }, ensure_ascii=False)
    pod_id = command("pod", "inspect", "--format", "{{.Id}}", "ia-docs-acceptance")
    items = {name: inspect(name) for name in (PROXY, ORCH)}
    for name, item in items.items():
        if (item.get("Pod") != pod_id or not item["State"]["Running"]
                or item["HostConfig"].get("AutoRemove")
                or (item["Config"].get("Labels") or {}).get("PODMAN_SYSTEMD_UNIT")):
            raise RuntimeError(f"{name}: expected a running standalone member of ia-docs-acceptance "
                               "without auto-remove or systemd supervision")
    proxy_mounts = items[PROXY].get("Mounts", [])
    if any(Path(m["Source"]).parent == CONFIG.parent
           and Path(m["Source"]).name.startswith("acceptance-litellm.rag-")
           and m["Destination"] == "/app/acceptance-litellm.yaml" for m in proxy_mounts):
        verify(document)
        return
    if not any(m["Source"] == str(CONFIG) and m["Destination"] == "/app/acceptance-litellm.yaml"
               for m in proxy_mounts):
        raise RuntimeError("unexpected test LiteLLM configuration mount")
    command("secret", "exists", RAG_SECRET)
    stamp = datetime.datetime.now().strftime("%Y%m%d%H%M%S")
    new_config = CONFIG.with_name(f"acceptance-litellm.rag-{stamp}.yaml")
    arguments = {
        PROXY: create_arguments(items[PROXY], f"{PROXY}-rag-{stamp}", new_config=new_config),
        ORCH: create_arguments(items[ORCH], f"{ORCH}-rag-{stamp}", env=ORCH_ENV),
    }
    details = CONFIG.stat()
    if not stat.S_ISREG(details.st_mode):
        raise RuntimeError("expected a regular LiteLLM configuration file")
    rendered = command("exec", "-i", PROXY, "/app/.venv/bin/python", "-c", RENDER_CONFIG,
                       data=json.dumps({"config": CONFIG.read_text(encoding="utf-8"), "gateway": GATEWAY}))
    json.loads(rendered)

    candidates = {}
    stopped = set()
    renamed = {}
    config_created = False
    try:
        fd = os.open(new_config, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        config_created = True
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            file.write(rendered + "\n")
            os.fchown(file.fileno(), details.st_uid, details.st_gid)
            os.fchmod(file.fileno(), stat.S_IMODE(details.st_mode))
        for name in (PROXY, ORCH):
            candidate = command("create", *arguments[name])
            candidates[name] = candidate
            check = inspect(candidate)
            if check.get("Pod") != pod_id or check["Image"] != items[name]["Image"]:
                raise RuntimeError(f"{name}: staged container image or pod differs")
            if name == ORCH:
                values = dict(entry.split("=", 1) for entry in check["Config"]["Env"] if "=" in entry)
                if any(values.get(key) != value for key, value in ORCH_ENV.items()):
                    raise RuntimeError(f"{name}: staged environment differs from acceptance settings")
        print("PASS: replacements prepared in ia-docs-acceptance", flush=True)

        for name in (ORCH, PROXY):
            command("stop", name)
            stopped.add(name)
            backup = f"{name}-before-rag-{stamp}"
            command("rename", name, backup)
            renamed[name] = backup
        for name in (PROXY, ORCH):
            command("rename", candidates[name], name)
            command("start", name)
        wait_ready()
        probe = command(
            "exec", "-i", ORCH, "python", "-c", PROBE_EMBEDDINGS, data=probe_input, timeout=100,
        ).splitlines()
        for line in probe[:-1]:
            print(line, flush=True)
        if not probe or probe[-1] != "READY":
            raise RuntimeError("test LiteLLM did not return a valid embedding")
        verify(document)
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
                    command("rename", renamed[name], name)
                if name in stopped:
                    command("start", name)
            except Exception:
                errors.append(f"restore {name}")
        if config_created and not errors:
            new_config.unlink()
        if errors:
            print("Rollback requires attention: " + ", ".join(errors), file=sys.stderr)
        elif stopped:
            print("Rollback: previous containers restarted", file=sys.stderr)
        raise
    print(f"PASS: active configuration {new_config}")
    print("Stopped rollback containers: " + ", ".join(renamed.values()))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("document", type=Path)
    args = parser.parse_args()
    if os.geteuid() != 0 or socket.gethostname().split(".")[0] != "ai-orch-01":
        sys.exit("Run this on ai-orch-01 as root")
    try:
        with open("/run/lock/ia-docs-rag-deploy.lock", "a", encoding="utf-8") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            apply(args.document)
    except subprocess.TimeoutExpired as error:
        sys.exit(f"Podman operation timed out after {error.timeout} seconds")
    except (OSError, RuntimeError, ValueError) as error:
        sys.exit(str(error))
