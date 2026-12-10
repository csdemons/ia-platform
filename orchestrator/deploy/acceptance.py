"""Run the isolated Qwen3.6 fallback and citation acceptance check on ai-orch-01."""

from datetime import date
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
from uuid import NAMESPACE_URL, uuid5
import xml.etree.ElementTree as ET
import zipfile

from site_config import CA, QDRANT, QDRANT_RESOLVE


COLLECTION = "ia_docs_acceptance"
DOCUMENT = "ia-platform-deployment-runbook-title"
NAMESPACE = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
CONTAINER_TEST = r"""
import asyncio
import json
import re
import sys
from unittest.mock import patch

import httpx

from orchestrator.app.main import app
from orchestrator.deploy import entrypoint

# Exec starts a new process. Reuse entrypoint's DSN bootstrap without
# starting a second Uvicorn listener in the pod.
with patch.object(entrypoint.uvicorn, "run"):
    entrypoint.run()


async def run():
    responses = []

    async def record(response):
        if response.request.url.path.endswith("/chat/completions"):
            observed = {
                "deployment": response.headers.get("x-litellm-model-id"),
                "fallbacks": response.headers.get("x-litellm-attempted-fallbacks"),
                "http": response.status_code,
            }
            await response.aread()
            try:
                body = response.json()
                choice = body["choices"][0]
                message = choice["message"]
                content = message.get("content")
                reasoning = message.get("reasoning_content") or message.get("reasoning")
                observed.update(
                    finish_reason=choice.get("finish_reason"),
                    content_chars=len(content) if isinstance(content, str) else None,
                    reasoning_chars=len(reasoning) if isinstance(reasoning, str) else None,
                    completion_tokens=(body.get("usage") or {}).get("completion_tokens"),
                )
                try:
                    data = json.loads(content)
                    observed["json_shape"] = (
                        "claims_object" if isinstance(data, dict) and "claims" in data
                        else "other_json"
                    )
                except (TypeError, ValueError):
                    observed["json_shape"] = "invalid_json"
            except (KeyError, IndexError, TypeError, ValueError):
                observed["json_shape"] = "unexpected_response"
            responses.append(observed)

    async with app.router.lifespan_context(app):
        runtime = app.state.runtime
        runtime.tools.model.client.event_hooks["response"].append(record)
        headers = {"Authorization": "Bearer " + runtime.settings.api_key.get_secret_value()}
        payload = {
            "question": (
                "Найди на титульной странице номер после слова «версия». "
                "В тексте утверждения запиши номер цифрами через точку. "
                "В цитате приведи слово «версия» вместе с номером дословно."
            ),
            "as_of": AS_OF,
            "document_id": DOCUMENT,
            "revision": REVISION,
        }
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://127.0.0.1:8002") as client:
            response = await client.post("/v1/docs", json=payload, headers=headers)

    result = response.json()
    if response.status_code != 200 or result.get("status") != "ok":
        sys.exit(f"FAIL: HTTP {response.status_code}, reason={result.get('reason') or result.get('detail')}, "
                 f"model responses={responses}")
    if (result["alias"] != "docs-default" or result["mode"] != "single"
            or result["signals"] or len(responses) != 1
            or responses[0]["deployment"] != "acceptance-qwen36"):
        sys.exit(f"FAIL: unexpected route, run_id={result['run_id']}, "
                 f"alias={result['alias']}, model responses={responses}")
    if responses[0]["fallbacks"] not in (None, "1"):
        sys.exit(f"FAIL: unexpected fallback count {responses[0]['fallbacks']}")

    evidence = []
    version = re.compile(r"(?<![\d.])1\.0(?!\d|\.\d)")
    for claim in result["claims"]:
        for citation in claim["citations"]:
            start, end = citation["start"], citation["end"]
            if not (citation["chunk_id"] == POINT_ID
                    and citation["document_id"] == DOCUMENT
                    and citation["revision"] == REVISION
                    and citation["page"] == 1
                    and 0 <= start < end <= len(SOURCE)
                    and SOURCE[start:end] == citation["quote"]):
                sys.exit("FAIL: citation does not match the extracted source and provenance")
            evidence.append((start, end, citation["quote"]))
    if not any(version.search(claim["text"]) for claim in result["claims"]):
        print("Текст утверждений:", [claim["text"] for claim in result["claims"]], flush=True)
        print("Сверенные цитаты:", evidence, flush=True)
        sys.exit("FAIL: the answer does not identify the expected version 1.0")
    if not any(version.search(quote) for _, _, quote in evidence):
        sys.exit("FAIL: none of the verified citations contains version 1.0")

    print(f"PASS: docs-default -> {responses[0]['deployment']}, run_id={result['run_id']}")
    if count := responses[0]["fallbacks"]:
        print(f"Fallbacks: {count}")
    for start, end, quote in evidence:
        print(f"PASS: source[{start}:{end}] == {quote!r}")


asyncio.run(run())
"""


def title_excerpt(path: Path) -> tuple[str, str]:
    content = path.read_bytes()
    with zipfile.ZipFile(path) as archive:
        root = ET.fromstring(archive.read("word/document.xml"))
    paragraphs = [
        "".join(node.text or "" for node in paragraph.iter(NAMESPACE + "t"))
        for paragraph in root.iter(NAMESPACE + "p")
    ]
    title = paragraphs.index("Регламент развёртывания ИИ-платформы")
    excerpt = paragraphs[title:title + 3]
    if len(excerpt) != 3 or "версия 1.0" not in excerpt[1]:
        raise ValueError("Unexpected runbook title page")
    return "\n".join(excerpt), hashlib.sha256(content).hexdigest()


def upsert(point: dict) -> None:
    key = subprocess.check_output([
        "podman", "secret", "inspect", "--showsecret", "--format", "{{.SecretData}}",
        "ia-orch-docs-qdrant-key",
    ], text=True).strip()
    if not key:
        raise ValueError("Qdrant key is empty")
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8") as payload:
        json.dump({"points": [point]}, payload, ensure_ascii=False)
        payload.flush()
        result = subprocess.run([
            "curl", "-fsS", "--noproxy", "*", "--connect-timeout", "5", "--max-time", "25",
            "--cacert", CA,
            *(["--resolve", QDRANT_RESOLVE] if QDRANT_RESOLVE else []),
            "--header", "@-", "--header", "Content-Type: application/json", "--request", "PUT",
            "--data-binary", "@" + payload.name,
            f"{QDRANT}/collections/{COLLECTION}/points?wait=true",
        ], input=f"api-key: {key}\n", capture_output=True, text=True, check=True)
    if json.loads(result.stdout)["result"]["status"] != "completed":
        raise RuntimeError("Qdrant did not confirm the upsert")


def main():
    if os.geteuid() != 0 or socket.gethostname().split(".")[0] != "ai-orch-01":
        sys.exit("Run this on ai-orch-01 as root")
    if len(sys.argv) != 2:
        sys.exit("Usage: acceptance.py path-to-runbook.docx")
    source, revision = title_excerpt(Path(sys.argv[1]))
    as_of = date(2026, 12, 10)
    point_id = str(uuid5(NAMESPACE_URL, f"{DOCUMENT}/{revision}"))
    upsert({
        "id": point_id,
        "vector": {},
        "payload": {
            "tenant_id": "acceptance", "acl_principals": ["docs-pilot"],
            "document_id": DOCUMENT, "revision": revision, "section": "title",
            "page": 1, "chunk_index": 0, "document_chunks": 1, "text": source,
            "effective_from": date(2026, 11, 27).toordinal(),
        },
    })
    print("Qdrant: title page excerpt indexed", flush=True)
    values = {
        "SOURCE": source, "REVISION": revision, "DOCUMENT": DOCUMENT,
        "AS_OF": as_of.isoformat(), "POINT_ID": point_id,
    }
    prefix = "".join(f"{key} = {value!r}\n" for key, value in values.items())
    subprocess.run([
        "podman", "exec", "-i", "-e", "ORCH_SETUP_SCHEMA=false",
        "-e", "ORCH_OUTPUT_TOKENS=4096",
        "ia-orch-docs", "python", "-",
    ], input=prefix + CONTAINER_TEST, text=True, check=True)


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as error:
        if error.stderr:
            print(error.stderr.strip(), file=sys.stderr)
        sys.exit(f"Command failed with exit status {error.returncode}: {error.cmd[0]}")
