from collections.abc import Awaitable, Callable
from typing import Any

import httpx
from pydantic import ValidationError

from orchestrator.app.contracts import (
    Chunk, DependencyUnavailable, DocumentRef, InputTooLarge, Question, Scope,
)


def evidence_filter(as_of, scope: Scope, ref: DocumentRef | None = None) -> dict:
    day = as_of.toordinal()
    must = [
        {"key": "tenant_id", "match": {"value": scope.tenant}},
        {"key": "acl_principals", "match": {"any": list(scope.principals)}},
        {"key": "effective_from", "range": {"lte": day}},
        {"should": [
            {"is_empty": {"key": "effective_to"}},
            {"key": "effective_to", "range": {"gt": day}},
        ]},
    ]
    if ref:
        must.extend([
            {"key": "document_id", "match": {"value": ref.document_id}},
            {"key": "revision", "match": {"value": ref.revision}},
        ])
    return {"must": must}


class QdrantEvidence:
    def __init__(
        self, client: httpx.AsyncClient, collection: str,
        embed: Callable[[str], Awaitable[list[float]]], limit: int,
        max_chunks: int, vector_name: str | None = None,
    ):
        self.client = client
        self.collection = collection
        self.embed = embed
        self.limit = limit
        self.max_chunks = max_chunks
        self.vector_name = vector_name

    async def _post(self, endpoint: str, body: dict) -> Any:
        try:
            response = await self.client.post(
                f"collections/{self.collection}/points/{endpoint}", json=body,
            )
            response.raise_for_status()
            return response.json()["result"]
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            raise DependencyUnavailable("qdrant_unavailable") from None

    @staticmethod
    def _chunk(point: dict) -> Chunk:
        try:
            payload = point["payload"]
            fields = {
                name: payload[name]
                for name in ("document_id", "revision", "section", "page", "chunk_index", "text")
            }
            return Chunk.model_validate({
                **fields, "id": str(point["id"]), "score": point.get("score"),
                "object_key": payload.get("object_key"),
                "document_chunks": payload.get("document_chunks"),
            }, strict=True)
        except (ValidationError, TypeError, KeyError):
            raise DependencyUnavailable("invalid_qdrant_payload") from None

    async def search(self, question: Question, scope: Scope) -> list[Chunk]:
        body = {
            "query": await self.embed(question.question),
            "filter": evidence_filter(question.as_of, scope),
            "limit": self.limit,
            "with_payload": True,
        }
        if self.vector_name:
            body["using"] = self.vector_name
        result = await self._post("query", body)
        try:
            return [self._chunk(point) for point in result["points"]]
        except (KeyError, TypeError):
            raise DependencyUnavailable("invalid_qdrant_response") from None

    async def _scroll(self, filters: dict) -> list[Chunk]:
        chunks = []
        offset = None
        seen_offsets = set()
        while True:
            body = {"filter": filters, "limit": 96, "with_payload": True}
            if offset is not None:
                body["offset"] = offset
            result = await self._post("scroll", body)
            try:
                chunks.extend(self._chunk(point) for point in result["points"])
                offset = result.get("next_page_offset")
            except (TypeError, KeyError, AttributeError):
                raise DependencyUnavailable("invalid_qdrant_response") from None
            if len(chunks) > self.max_chunks:
                raise InputTooLarge("too_many_chunks")
            if offset is None:
                return sorted(chunks, key=lambda chunk: chunk.chunk_index)
            if offset in seen_offsets or not result["points"]:
                raise DependencyUnavailable("invalid_qdrant_cursor")
            seen_offsets.add(offset)

    async def document(self, ref: DocumentRef, scope: Scope) -> list[Chunk]:
        return await self._scroll(evidence_filter(ref.as_of, scope, ref))

    async def sections(self, ref: DocumentRef, sections: list[str], scope: Scope) -> list[Chunk]:
        filters = evidence_filter(ref.as_of, scope, ref)
        filters["must"].append({"key": "section", "match": {"any": sections}})
        return await self._scroll(filters)
