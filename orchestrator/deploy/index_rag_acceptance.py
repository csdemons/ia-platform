"""Index source-checked passages from the IA Platform runbook on ai-orch-01."""

import argparse
from datetime import date
import hashlib
import json
import math
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
from uuid import NAMESPACE_URL, uuid5
import xml.etree.ElementTree as ET
import zipfile

from site_config import CA, GATEWAY, GATEWAY_RESOLVE, QDRANT, QDRANT_RESOLVE


COLLECTION = "ia_docs_rag_acceptance"
DOCUMENT = "ia-platform-deployment-runbook"
EXPECTED_DOCX = "2c475c52bd31f8f16cc260203e11d6ea00d90f4495724e61a6ee738d980f0706"
AS_OF = date(2026, 12, 10)
# Paragraph indices refer to the direct paragraph elements in the DOCX body.
# Page numbers were verified against the LibreOffice rendering of this exact DOCX.
SOURCES = (
    (6, 6, 1, "Титульная страница"),
    (38, 38, 3, "1"),
    (39, 39, 3, "1"),
    (46, 46, 3, "2"),
    (108, 108, 7, "7.1"),
    (110, 110, 7, "7.2"),
    (111, 111, 7, "7.2"),
    (113, 113, 7, "7.2"),
    (120, 120, 7, "7.3"),
    (124, 124, 8, "7.4"),
    (142, 142, 9, "9"),
    (150, 150, 9, "10"),
    (159, 159, 9, "11"),
    (182, 183, 10, "12.4"),
    (184, 185, 10, "12.4"),
)
QUERIES = (
    ("Какой объём недавних данных можно потерять и за какое время нужно вернуть систему в работу?", "9"),
    ("Что происходит с ответом, если приведённый кусок текста отсутствует в источнике?", "12.4"),
    ("Как часто делают полную копию базы и когда проверяют, что из неё можно восстановиться?", "7.1"),
)
QUERY_INSTRUCTION = "Given a web search query, retrieve relevant passages that answer the query"
NO_SOURCE_QUERY = "Какая температура на поверхности Венеры?"
NS = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}


def load_source(path: Path) -> tuple[str, list[dict]]:
    revision = hashlib.sha256(path.read_bytes()).hexdigest()
    if revision != EXPECTED_DOCX:
        raise RuntimeError(f"Unexpected document SHA-256: {revision}")
    with zipfile.ZipFile(path) as archive:
        root = ET.fromstring(archive.read("word/document.xml"))
    paragraphs = [
        "".join(node.text or "" for node in p.findall(".//w:t", NS))
        for p in root.findall("./w:body/w:p", NS)
    ]
    chunks = []
    for index, (first, last, page, section) in enumerate(SOURCES):
        text = "\n".join(paragraphs[first:last + 1])
        if not text.strip():
            raise RuntimeError(f"Empty source paragraphs: {first}-{last}")
        chunks.append({
            "tenant_id": "acceptance", "acl_principals": ["docs-pilot"],
            "document_id": DOCUMENT, "revision": revision, "section": section,
            "page": page, "chunk_index": index, "document_chunks": len(SOURCES),
            "effective_from": date(2026, 12, 9).toordinal(),
            "text": text,
        })
    return revision, chunks


def secret(name: str) -> str:
    value = subprocess.check_output([
        "podman", "secret", "inspect", "--showsecret", "--format", "{{.SecretData}}", name,
    ], text=True).strip()
    if not value or "\n" in value or "\r" in value:
        raise RuntimeError(f"Invalid Podman secret: {name}")
    return value


class Client:
    def __init__(self, base: str, resolve: str | None, header: str):
        self.base = base
        self.resolve = resolve
        self.header = header

    def request(self, method: str, path: str, payload=None, *, allowed=(200,)):
        cmd = [
            "curl", "-sS", "--noproxy", "*", "--connect-timeout", "6",
            "--max-time", "75", "--cacert", CA,
            *(["--resolve", self.resolve] if self.resolve else []),
            "--header", "@-", "--request", method, "-w", "\n%{http_code}",
            self.base + path,
        ]
        if payload is None:
            result = subprocess.run(cmd, input=self.header + "\n",
                                    capture_output=True, text=True, check=True)
        else:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8") as file:
                json.dump(payload, file, ensure_ascii=False)
                file.flush()
                result = subprocess.run(
                    cmd + ["-H", "Content-Type: application/json", "--data-binary", "@" + file.name],
                    input=self.header + "\n", capture_output=True, text=True, check=True,
                )
        raw, _, status = result.stdout.rpartition("\n")
        if int(status) not in allowed:
            try:
                error = json.loads(raw)
                detail = error.get("status", error.get("error", {}))
            except ValueError:
                detail = "non-JSON response"
            raise RuntimeError(f"{method} {path}: HTTP {status}, {str(detail)[:220]}")
        return int(status), json.loads(raw)


def embed(client: Client, text: str) -> list[float]:
    _, response = client.request("POST", "/v1/embeddings", {
        "model": "docs-embedding", "input": text,
    })
    vector = response["data"][0]["embedding"]
    if len(vector) != 1024 or not all(math.isfinite(x) for x in vector) or not any(vector):
        raise RuntimeError("Embedding is not a finite, nonzero 1024-dimensional vector")
    return vector


def main():
    if os.geteuid() != 0 or socket.gethostname().split(".")[0] != "ai-orch-01":
        sys.exit("Run this on ai-orch-01 as root")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("document", type=Path)
    parser.add_argument("--compare-only", action="store_true",
                        help="Compare query embeddings against the existing index without writing to it")
    args = parser.parse_args()
    revision, chunks = load_source(args.document)
    qdrant = Client(QDRANT, QDRANT_RESOLVE,
                    "api-key: " + secret("ia-orch-docs-qdrant-key"))
    gateway = Client(GATEWAY, GATEWAY_RESOLVE,
                     "Authorization: Bearer " + secret("ia-orch-docs-rag-upstream"))
    path = f"/collections/{COLLECTION}"

    if args.compare_only:
        check_vector_config(qdrant.request("GET", path)[1])
        for instruction in (None, QUERY_INSTRUCTION):
            report_queries(qdrant, gateway, path, revision, instruction=instruction, include_negative=True)
        return

    # Verify the embedding route before creating or modifying the collection.
    first_vector = embed(gateway, chunks[0]["text"])
    status, config = qdrant.request("GET", path, allowed=(200, 404))
    if status == 404:
        qdrant.request("PUT", path, {"vectors": {"size": 1024, "distance": "Cosine"}})
        _, config = qdrant.request("GET", path)
    check_vector_config(config)

    points = []
    for index, chunk in enumerate(chunks):
        vector = first_vector if index == 0 else embed(gateway, chunk["text"])
        points.append({
            "id": str(uuid5(NAMESPACE_URL, f"{DOCUMENT}/{revision}/{index}")),
            "vector": vector, "payload": chunk,
        })
    _, update = qdrant.request("PUT", path + "/points?wait=true", {"points": points})
    if update["result"]["status"] != "completed":
        raise RuntimeError("Qdrant did not confirm the upsert")
    print(f"PASS: {COLLECTION}, indexed={len(points)}, dimensions=1024, distance=Cosine", flush=True)

    misses = report_queries(qdrant, gateway, path, revision)
    if misses:
        sys.exit(f"Review required: {misses} query(s) missed the expected section in top 3.")


def check_vector_config(config: dict) -> None:
    vector_config = config["result"]["config"]["params"]["vectors"]
    if vector_config.get("size") != 1024 or vector_config.get("distance") != "Cosine":
        raise RuntimeError(f"{COLLECTION}: incompatible vector configuration")


def report_queries(qdrant: Client, gateway: Client, path: str, revision: str,
                   *, instruction: str | None = None, include_negative: bool = False) -> int:
    filters = {"must": [
        {"key": "tenant_id", "match": {"value": "acceptance"}},
        {"key": "acl_principals", "match": {"any": ["docs-pilot"]}},
        {"key": "effective_from", "range": {"lte": AS_OF.toordinal()}},
        {"should": [
            {"is_empty": {"key": "effective_to"}},
            {"key": "effective_to", "range": {"gt": AS_OF.toordinal()}},
        ]},
    ]}
    queries = (*QUERIES, (NO_SOURCE_QUERY, None)) if include_negative else QUERIES
    if include_negative:
        print(f"=== {'Instruct + Query' if instruction else 'Raw query'} ===", flush=True)

    misses = 0
    for index, (question, expected) in enumerate(queries, start=1):
        query = f"Instruct: {instruction}\nQuery: {question}" if instruction else question
        _, response = qdrant.request("POST", path + "/points/query", {
            "query": embed(gateway, query), "filter": filters,
            "limit": 4, "with_payload": ["section", "page", "document_id", "revision"],
        })
        hits = response["result"]["points"]
        ranks = [f"§{hit['payload']['section']} стр.{hit['payload']['page']}={hit['score']:.4f}"
                 for hit in hits]
        if expected is None:
            score = f"{hits[0]['score']:.4f}" if hits else "no hits"
            print(f"Negative control, best score={score}", flush=True)
            continue
        rank = next((
            position for position, hit in enumerate(hits, start=1)
            if hit["payload"]["section"] == expected and hit["payload"]["document_id"] == DOCUMENT
            and hit["payload"]["revision"] == revision
        ), None)
        matched = rank is not None and rank <= 3
        misses += not matched
        print(f"Query {index}, expected §{expected}, rank={rank or '>4'}, "
              f"top-3={'PASS' if matched else 'FAIL'}: " + ", ".join(ranks), flush=True)
    if include_negative:
        print(f"Expected section in top 3: {len(QUERIES) - misses}/{len(QUERIES)}", flush=True)
    return misses


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as error:
        sys.exit(f"{error.cmd[0]} failed: {(error.stderr or '').strip()}")
    except (OSError, ValueError, RuntimeError) as error:
        sys.exit(str(error))
