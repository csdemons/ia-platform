"""Replay a blocked acceptance draft against Qwen4 with stricter quote instructions."""

import argparse
import os
import socket
import subprocess
from uuid import UUID

from site_config import GATEWAY
from index_rag_acceptance import secret


GATEWAY_SECRET = "ia-orch-docs-qwen4-upstream"
QUOTE_INSTRUCTION = (
    "Для quote скопируй короткий непрерывный фрагмент из text указанного чанка. "
    "Сохраняй исходные знаки, включая кавычки «» и тире. "
    "Если фрагмент захватывает перенос строки, запиши перенос одним обычным пробелом. "
)
CONTAINER_CHECK = r"""
import asyncio
import re
import ssl
import sys
from unittest.mock import patch

import httpx
from orchestrator.app.contracts import Chunk, DependencyUnavailable, InvalidAnswer
from orchestrator.app.main import app
from orchestrator.checks.citations import _literal_pattern, validate_claims
from orchestrator.deploy import entrypoint
from orchestrator.graphs.docs import INSTRUCTION, _payload
from orchestrator.tools.litellm import LiteLLM

with patch.object(entrypoint.uvicorn, "run"):
    entrypoint.run()


async def run():
    async with app.router.lifespan_context(app):
        runtime = app.state.runtime
        if runtime.scope.tenant != "acceptance":
            sys.exit("Expected the acceptance tenant")
        record = await runtime.runs.lookup(RUN_ID, runtime.scope.tenant)
        if not record or (record["mode"], record["model_alias"], record["reason"]) != (
            "rag", "docs-default", "unverified_quote"
        ):
            sys.exit("Expected a blocked RAG run with unverified_quote")
        config = {"configurable": {"thread_id": RUN_ID}}
        async for snapshot in runtime.graph.aget_state_history(config, limit=20):
            if isinstance(snapshot.values.get("draft"), dict):
                question = snapshot.values["question"]["question"]
                chunks = [Chunk.model_validate(item) for item in snapshot.values["chunks"]]
                break
        else:
            sys.exit("Draft checkpoint not found")

        model_ids = []

        async def record_deployment(response):
            model_ids.append(response.headers.get("x-litellm-model-id"))

        context = ssl.create_default_context(cafile=runtime.settings.ca_file)
        async with httpx.AsyncClient(
            base_url=GATEWAY_URL + "/v1/",
            headers={"Authorization": "Bearer " + KEY},
            verify=context, trust_env=False, timeout=runtime.settings.upstream_timeout,
            event_hooks={"response": [record_deployment]},
        ) as client:
            model = LiteLLM(client, "docs-embedding", runtime.settings.output_tokens)
            legacy_sentence = "Если свидетельств для утверждения нет, не включай его. "
            instruction = INSTRUCTION
            if QUOTE_INSTRUCTION not in instruction:
                if instruction.count(legacy_sentence) != 1:
                    sys.exit("Expected one instruction anchor")
                instruction = instruction.replace(legacy_sentence, QUOTE_INSTRUCTION + legacy_sentence)
            payload = _payload(question, chunks)
            by_id = {chunk.id: chunk for chunk in chunks}
            passed = 0
            for number in range(1, TRIALS + 1):
                raw = None
                try:
                    raw = await model.generate("docs-default", instruction, payload)
                    if model_ids[-1] != "gateway-qwen4-docs":
                        sys.exit(f"Unexpected gateway deployment: {model_ids[-1]}")
                    claims = validate_claims(raw, chunks)
                except (DependencyUnavailable, InvalidAnswer) as error:
                    print(f"Trial {number}: FAIL {error}", flush=True)
                    if str(error) == "unverified_quote":
                        for claim in raw["claims"]:
                            for cite in claim["citations"]:
                                chunk = by_id.get(cite["chunk_id"])
                                if chunk and not re.search(_literal_pattern(cite["quote"]), chunk.text):
                                    print(f"  §{chunk.section}: {cite['quote']!r}", flush=True)
                    continue
                citations = [citation for claim in claims for citation in claim.citations]
                if not any(c.section == "12.4" and "ответ блокируется" in c.quote.lower()
                           for c in citations):
                    print(f"Trial {number}: FAIL no verified evidence for the expected answer", flush=True)
                    continue
                passed += 1
                print(f"Trial {number}: PASS gateway-qwen4-docs, verified citations={len(citations)}", flush=True)

            if passed != TRIALS:
                sys.exit(f"Review required: {passed}/{TRIALS} trials passed")
            print(f"PASS: {passed}/{TRIALS}, original citation validator", flush=True)


asyncio.run(run())
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_id", type=UUID)
    parser.add_argument("--trials", type=int, choices=range(1, 6), default=3)
    args = parser.parse_args()
    if os.geteuid() != 0 or socket.gethostname().split(".")[0] != "ai-orch-01":
        parser.exit(1, "Run this on ai-orch-01 as root\n")
    values = {
        "GATEWAY_URL": GATEWAY,
        "RUN_ID": str(args.run_id), "KEY": secret(GATEWAY_SECRET),
        "TRIALS": args.trials, "QUOTE_INSTRUCTION": QUOTE_INSTRUCTION,
    }
    source = "".join(f"{key} = {value!r}\n" for key, value in values.items())
    result = subprocess.run(
        ["podman", "exec", "-i", "-e", "ORCH_SETUP_SCHEMA=false", "ia-orch-docs", "python", "-"],
        input=source + CONTAINER_CHECK, text=True,
    )
    raise SystemExit(result.returncode)


if __name__ == "__main__":
    main()
