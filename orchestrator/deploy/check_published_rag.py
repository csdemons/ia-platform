"""Verify RAG against the host-published orchestrator endpoint on ai-orch-01."""

import argparse
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from uuid import NAMESPACE_URL, uuid5

from index_rag_acceptance import AS_OF, COLLECTION, DOCUMENT, NO_SOURCE_QUERY, QUERIES, load_source


ORCH = "ia-orch-docs"
PROXY = "ia-docs-test-litellm"
BASE_URL = "http://127.0.0.1:8002"


def podman(*args):
    return subprocess.check_output(["podman", *args], text=True)


class DeploymentMismatch(SystemExit):
    def __init__(self, expected, observed, run_id):
        self.run_id = run_id
        super().__init__(f"FAIL: expected deployment {expected}, observed {observed}, run_id={run_id}")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def preflight():
    names = (
        "ORCH_COLLECTION", "ORCH_EMBEDDING_ALIAS", "ORCH_MIN_SCORE", "ORCH_MIN_MARGIN",
        "ORCH_OUTPUT_TOKENS", "ORCH_SETUP_SCHEMA", "ORCH_TENANT", "ORCH_PRINCIPALS",
        "ORCH_DEFAULT_CONTEXT_TOKENS", "ORCH_RESERVE_CONTEXT_TOKENS",
    )
    for item in json.loads(podman("container", "inspect", ORCH, PROXY)):
        config = item["Config"]
        labels = config.get("Labels") or {}
        command = config.get("CreateCommand") or []
        restart = item["HostConfig"].get("RestartPolicy") or {}
        print(f"{item['Name']}: pod={item.get('Pod')}, image={item['Image']}, "
              f"running={item['State']['Running']}, auto_remove={item['HostConfig'].get('AutoRemove')}, "
              f"restart={restart.get('Name')}, unit={labels.get('PODMAN_SYSTEMD_UNIT', '-')}")
        for mount in item.get("Mounts", []):
            print(f"  {mount['Source']} -> {mount['Destination']}")
        for entry in config.get("Env") or []:
            if entry.partition("=")[0] in names:
                print(f"  {entry}")
        print(f"  create_command_available={bool(command)}")
    present = subprocess.run(["podman", "secret", "exists", "ia-orch-docs-rag-upstream"]).returncode == 0
    print(f"ia-orch-docs-rag-upstream: {'present' if present else 'missing'}")


def verify(document, *, expected_deployment=None):
    revision, chunks = load_source(document)
    sources = {
        str(uuid5(NAMESPACE_URL, f"{DOCUMENT}/{revision}/{idx}")): chunk
        for idx, chunk in enumerate(chunks)
    }
    settings = json.loads(podman(
        "exec", ORCH, "python", "-c",
        "import json, os; print(json.dumps({name: os.getenv(name) for name in "
        "('ORCH_API_KEY', 'ORCH_COLLECTION', 'ORCH_MIN_SCORE', 'ORCH_EMBEDDING_ALIAS')}))",
    ))
    if (settings["ORCH_COLLECTION"] != COLLECTION or settings["ORCH_EMBEDDING_ALIAS"] != "docs-embedding"
            or float(settings["ORCH_MIN_SCORE"] or "0") != 0.5):
        raise SystemExit("FAIL: published container does not have the acceptance RAG settings")
    token = settings["ORCH_API_KEY"]
    if not token:
        raise SystemExit("FAIL: public API credential is missing in the container")

    http = build_opener(ProxyHandler({}), NoRedirect())

    def request(path, payload=None):
        data = json.dumps(payload).encode() if payload is not None else None
        req = Request(BASE_URL + path, data=data, headers={
            "Authorization": f"Bearer {token}", "Content-Type": "application/json",
        })
        try:
            with http.open(req, timeout=620 if payload else 10) as response:
                return json.load(response), response.headers.get("X-IA-LLM-Deployments")
        except HTTPError as error:
            try:
                detail = json.load(error).get("detail")
            except ValueError:
                detail = None
            reason = detail.get("reason") if isinstance(detail, dict) else None
            raise SystemExit(f"FAIL: {path}, HTTP {error.code}, reason={reason}") from None
        except (URLError, TimeoutError) as error:
            raise SystemExit(f"FAIL: {path}, {error}") from None

    def query(question):
        return request("/v1/docs", {"question": question, "as_of": AS_OF.isoformat()})

    if request("/health")[0].get("service") != "docs-orchestrator":
        raise SystemExit("FAIL: unexpected service on port 8002")

    for question in (NO_SOURCE_QUERY, QUERIES[0][0]):
        result, deployment = query(question)
        if (result.get("status"), result.get("mode"), result.get("reason"),
                result.get("alias"), result.get("claims")) != (
                "no_source", "rag", "no_eligible_source", None, []):
            raise SystemExit(f"FAIL: expected no_source, run_id={result.get('run_id')}")
        if expected_deployment and deployment:
            raise SystemExit(f"FAIL: no_source unexpectedly has deployment {deployment}")
        print(f"PASS: published API, no_source, run_id={result['run_id']}", flush=True)

    result, deployment = query(QUERIES[1][0])
    if (result.get("status"), result.get("mode"), result.get("alias")) != ("ok", "rag", "docs-default"):
        raise SystemExit(f"FAIL: status={result.get('status')}, reason={result.get('reason')}, "
                         f"run_id={result.get('run_id')}")
    if expected_deployment and deployment != expected_deployment:
        raise DeploymentMismatch(expected_deployment, deployment, result.get("run_id"))
    citations = [citation for claim in result["claims"] for citation in claim["citations"]]
    for citation in citations:
        source = sources.get(citation["chunk_id"])
        start, end = citation["start"], citation["end"]
        if (source is None or any(citation[field] != source[field]
                                  for field in ("document_id", "revision", "section", "page"))
                or not 0 <= start < end <= len(source["text"])
                or source["text"][start:end] != citation["quote"]):
            raise SystemExit("FAIL: citation differs from original DOCX")
    if not any(c["section"] == QUERIES[1][1] and "ответ блокируется" in c["quote"].lower()
               for c in citations):
        raise SystemExit("FAIL: no verified citation states that the answer is blocked")
    print(f"PASS: published API, mode=rag, alias=docs-default, run_id={result['run_id']}")
    if expected_deployment:
        print(f"PASS: published API, deployment={deployment}, run_id={result['run_id']}")
    for c in citations:
        print(f"PASS: §{c['section']} p.{c['page']} source[{c['start']}:{c['end']}] == {c['quote']!r}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--preflight", action="store_true")
    group.add_argument("--verify", type=Path, metavar="DOCX")
    parser.add_argument("--expected-deployment")
    args = parser.parse_args()
    if os.geteuid() != 0 or socket.gethostname().split(".")[0] != "ai-orch-01":
        sys.exit("Run this on ai-orch-01 as root")
    if args.preflight:
        preflight()
    else:
        verify(args.verify, expected_deployment=args.expected_deployment)
