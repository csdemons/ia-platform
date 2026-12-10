"""Check source discovery and citations with the existing ai-orch-01 acceptance pod."""

import argparse
import os
from pathlib import Path
import socket
import subprocess
import sys
from uuid import NAMESPACE_URL, uuid5

from site_config import GATEWAY
from index_rag_acceptance import AS_OF, COLLECTION, DOCUMENT, NO_SOURCE_QUERY, QUERIES, load_source, secret


CONTAINER_TEST = r"""
import asyncio
import ssl
from unittest.mock import patch

import httpx
from orchestrator.app.main import app
from orchestrator.deploy import entrypoint
from orchestrator.tools.litellm import LiteLLM

with patch.object(entrypoint.uvicorn, "run"):
    entrypoint.run()


async def run():
    embedding_calls = []
    model_calls = []

    async def record_embedding(response):
        embedding_calls.append(response.status_code)

    async def record_model(response):
        if response.request.url.path.endswith("/chat/completions"):
            model_calls.append({
                "http": response.status_code,
                "deployment": response.headers.get("x-litellm-model-id"),
                "fallbacks": response.headers.get("x-litellm-attempted-fallbacks"),
            })

    async with app.router.lifespan_context(app):
        runtime = app.state.runtime
        headers = {"Authorization": "Bearer " + runtime.settings.api_key.get_secret_value()}
        tls = ssl.create_default_context(cafile=runtime.settings.ca_file)
        if runtime.scope.tenant != "acceptance" or runtime.scope.principals != ("docs-pilot",):
            raise SystemExit("FAIL: unexpected acceptance scope")

        async with (
            httpx.AsyncClient(
                base_url=GATEWAY_URL + "/v1/",
                headers={"Authorization": "Bearer " + UPSTREAM_KEY},
                verify=tls, trust_env=False, timeout=runtime.settings.upstream_timeout,
                event_hooks={"response": [record_embedding]},
            ) as embedding_http,
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8002",
                headers=headers,
            ) as client,
        ):
            # Override only the embeddings client in this process. Chat uses the
            # original acceptance LiteLLM sidecar, including its fallback.
            runtime.tools.evidence.embed = LiteLLM(embedding_http, "docs-embedding", 4096).embed
            runtime.tools.model.client.event_hooks["response"].append(record_model)

            async def check(question, status):
                before = len(embedding_calls)
                response = await client.post("/v1/docs", json={"question": question, "as_of": AS_OF})
                result = response.json()
                if (response.status_code != 200 or result.get("status") != status
                        or result.get("mode") != "rag" or embedding_calls[before:] != [200]):
                    raise SystemExit(
                        f"FAIL: HTTP {response.status_code}, expected={status}, "
                        f"status={result.get('status')}, reason={result.get('reason') or result.get('detail')}, "
                        f"embeddings={embedding_calls}, model_calls={model_calls}"
                    )
                return result

            for question in (NEGATIVE, BELOW_THRESHOLD):
                rejected = await check(question, "no_source")
                if (model_calls or rejected["claims"] or rejected["alias"] is not None
                        or rejected["reason"] != "no_eligible_source"):
                    raise SystemExit("FAIL: no_source unexpectedly proceeded to generation")
                print(f"PASS: no_source, chat_calls=0, run_id={rejected['run_id']}", flush=True)

            result = await check(QUESTION, "ok")
            if (result["alias"] != "docs-default" or len(model_calls) != 1
                    or model_calls[0]["http"] != 200
                    or model_calls[0]["deployment"] != "acceptance-qwen36"
                    or model_calls[0]["fallbacks"] != "1"):
                raise SystemExit(f"FAIL: alias={result['alias']}, model_calls={model_calls}")

            verified = []
            for claim in result["claims"]:
                for citation in claim["citations"]:
                    source = SOURCES.get(citation["chunk_id"])
                    if source is None or any(
                        citation[field] != source[field]
                        for field in ("document_id", "revision", "section", "page")
                    ):
                        raise SystemExit("FAIL: citation provenance differs from DOCX")
                    start, end = citation["start"], citation["end"]
                    if not (0 <= start < end <= len(source["text"])
                            and source["text"][start:end] == citation["quote"]):
                        raise SystemExit("FAIL: citation offsets differ from DOCX")
                    verified.append(citation)
            if not any(c["section"] == EXPECTED_SECTION and "ответ блокируется" in c["quote"].lower()
                       for c in verified):
                raise SystemExit("FAIL: no verified citation states that the answer is blocked")
            print(f"PASS: mode=rag, route=docs-default -> acceptance-qwen36, "
                  f"fallbacks=1, run_id={result['run_id']}", flush=True)
            for c in verified:
                print(f"PASS: §{c['section']} p.{c['page']} "
                      f"source[{c['start']}:{c['end']}] == {c['quote']!r}", flush=True)


asyncio.run(run())
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("document", type=Path)
    args = parser.parse_args()
    if os.geteuid() != 0 or socket.gethostname().split(".")[0] != "ai-orch-01":
        sys.exit("Run this on ai-orch-01 as root")

    revision, chunks = load_source(args.document)
    question, expected_section = QUERIES[1]
    values = {
        "GATEWAY_URL": GATEWAY,
        "UPSTREAM_KEY": secret("ia-orch-docs-rag-upstream"),
        "AS_OF": AS_OF.isoformat(),
        "QUESTION": question,
        "NEGATIVE": NO_SOURCE_QUERY,
        "BELOW_THRESHOLD": QUERIES[0][0],
        "EXPECTED_SECTION": expected_section,
        "SOURCES": {
            str(uuid5(NAMESPACE_URL, f"{DOCUMENT}/{revision}/{idx}")): chunk
            for idx, chunk in enumerate(chunks)
        },
    }
    script = "".join(f"{key} = {value!r}\n" for key, value in values.items()) + CONTAINER_TEST
    result = subprocess.run([
        "podman", "exec", "-i", "-e", "ORCH_SETUP_SCHEMA=false",
        "-e", f"ORCH_COLLECTION={COLLECTION}", "-e", "ORCH_MIN_SCORE=0.5",
        "-e", "ORCH_OUTPUT_TOKENS=4096", "ia-orch-docs", "python", "-",
    ], input=script, text=True)
    sys.exit(result.returncode)


if __name__ == "__main__":
    main()
