"""Diagnose one published RAG run while the Qwen4 test sidecar is still live."""

import json
import subprocess
from uuid import UUID

from index_rag_acceptance import secret
from site_config import GATEWAY


REPLAY = r"""
import asyncio
import json
import ssl
import sys
import time
from unittest.mock import patch

import httpx
from orchestrator.app.contracts import Chunk
from orchestrator.app.main import app
from orchestrator.checks.citations import SCHEMA
from orchestrator.deploy import entrypoint
from orchestrator.graphs.docs import INSTRUCTION, _payload

params = json.load(sys.stdin)

with patch.object(entrypoint.uvicorn, "run"):
    entrypoint.run()


async def probe(label, url, key, tls, body, expected, timeout):
    started = time.monotonic()
    try:
        async with httpx.AsyncClient(
            base_url=url.rstrip("/") + "/", verify=tls, timeout=timeout, trust_env=False,
            headers={"Authorization": "Bearer " + key},
        ) as client:
            response = await client.post("chat/completions", json=body)
    except httpx.HTTPError as error:
        print(f"{label}: {type(error).__name__}, seconds={time.monotonic()-started:.1f}", flush=True)
        return False

    deployment = response.headers.get("x-litellm-model-id")
    fallback = response.headers.get("x-litellm-attempted-fallbacks")
    print(f"{label}: HTTP {response.status_code}, deployment={deployment}, "
          f"fallbacks={fallback}, seconds={time.monotonic()-started:.1f}", flush=True)
    try:
        result = response.json()
    except ValueError:
        print(f"{label}: non-JSON response", flush=True)
        return False
    if not response.is_success:
        error = result.get("error")
        message = str((error or {}).get("message", "") if isinstance(error, dict) else error).lower()
        indicators = {
            "context_limit": ("context length", "context window", "too many tokens",
                              "context size", "n_ctx", "maximum context"),
            "timeout": ("timeout", "timed out", "deadline"),
            "readiness": ("loading model", "overloaded", "no slot", "unavailable"),
            "auth": ("authentication", "unauthorized", "api key", "not allowed"),
            "network": ("connection error", "connection refused", "certificate", "dns"),
            "schema": ("schema", "response_format", "grammar"),
            "rate_limit": ("rate limit", "too many requests", "cooldown"),
        }
        flags = [name for name, patterns in indicators.items() if any(p in message for p in patterns)]
        print(f"{label}: indicators={','.join(flags) or 'unclassified'}", flush=True)
        return False
    try:
        choice = result["choices"][0]
        finish = choice["finish_reason"]
        print(f"{label}: finish_reason={finish}, usage={result.get('usage', {}).get('completion_tokens')}",
              flush=True)
    except (AttributeError, IndexError, KeyError, TypeError):
        return False
    return deployment == expected and fallback in (None, "0") and finish == "stop"


async def replay():
    async with app.router.lifespan_context(app):
        runtime = app.state.runtime
        settings = runtime.settings
        if runtime.scope.tenant != "acceptance":
            sys.exit("Expected the acceptance tenant")
        record = await runtime.runs.lookup(params["run_id"], runtime.scope.tenant)
        if not record or (record["mode"], record["model_alias"]) != ("rag", "docs-default"):
            sys.exit("Expected a recorded acceptance RAG request for docs-default")

        config = {"configurable": {"thread_id": params["run_id"]}}
        snapshot = await runtime.graph.aget_state(config)
        values = snapshot.values
        chunks = [Chunk.model_validate(item) for item in values["chunks"]]
        payload = _payload(values["question"]["question"], chunks)
        body = {
            "model": "docs-default",
            "messages": [
                {"role": "system", "content": INSTRUCTION},
                {"role": "user", "content": payload},
            ],
            "max_tokens": settings.output_tokens,
            "temperature": 0.1,
            "stream": False,
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": "grounded_answer", "strict": True, "schema": SCHEMA},
            },
            "disable_fallbacks": True,
        }
        tls = ssl.create_default_context(cafile=settings.ca_file)
        if await probe("RAG via sidecar", settings.litellm_url,
                       settings.litellm_key.get_secret_value(), tls, body, "acceptance-qwen4",
                       settings.upstream_timeout):
            print("PRIMARY_REPLAY_OK", flush=True)
            return
        await probe("RAG via main LiteLLM", params["gateway"] + "/v1/",
                    params["key"], tls, body, "gateway-qwen4-docs", settings.upstream_timeout)


asyncio.run(replay())
"""


def diagnose(run_id):
    run_id = str(UUID(run_id))
    payload = json.dumps({
        "run_id": run_id, "key": secret("ia-orch-docs-qwen4-upstream"), "gateway": GATEWAY,
    })
    try:
        result = subprocess.run(
            ["podman", "exec", "-i", "-e", "ORCH_SETUP_SCHEMA=false", "ia-orch-docs",
             "python", "-c", REPLAY],
            input=payload, text=True, capture_output=True, timeout=540,
        )
    except subprocess.TimeoutExpired:
        print("RAG diagnostics timed out", flush=True)
        return False
    if result.stdout:
        print(result.stdout.strip(), flush=True)
    if result.returncode:
        # Keep tracebacks and arbitrary upstream errors out of deployment output.
        print(f"RAG diagnostics exited with status {result.returncode}", flush=True)
    return result.returncode == 0 and result.stdout.rstrip().endswith("PRIMARY_REPLAY_OK")
