import json
import math

import httpx

from orchestrator.app.contracts import DependencyUnavailable, InvalidAnswer
from orchestrator.checks.citations import SCHEMA


class LiteLLM:
    def __init__(self, client: httpx.AsyncClient, embedding_alias: str, output_tokens: int):
        self.client = client
        self.embedding_alias = embedding_alias
        self.output_tokens = output_tokens

    async def embed(self, text: str) -> list[float]:
        try:
            response = await self.client.post("embeddings", json={
                "model": self.embedding_alias,
                "input": text,
            })
            response.raise_for_status()
            vector = response.json()["data"][0]["embedding"]
            if not isinstance(vector, list) or not vector or not all(
                type(value) in (float, int) and math.isfinite(value) for value in vector
            ):
                raise ValueError("invalid vector")
            return vector
        except (httpx.HTTPError, KeyError, TypeError, IndexError, ValueError):
            raise DependencyUnavailable("embeddings_unavailable") from None

    async def generate(self, alias: str, instruction: str, payload: str) -> object:
        try:
            response = await self.client.post("chat/completions", json={
                "model": alias,
                "messages": [
                    {"role": "system", "content": instruction},
                    {"role": "user", "content": payload},
                ],
                "max_tokens": self.output_tokens,
                "temperature": 0.1,
                "stream": False,
                "response_format": {
                    "type": "json_schema",
                    "json_schema": {"name": "grounded_answer", "strict": True, "schema": SCHEMA},
                },
            })
            response.raise_for_status()
        except httpx.HTTPError:
            raise DependencyUnavailable("model_unavailable") from None
        try:
            choice = response.json()["choices"][0]
            if choice.get("finish_reason") != "stop":
                raise ValueError("incomplete response")
            return json.loads(choice["message"]["content"])
        except (KeyError, IndexError, TypeError, ValueError):
            raise InvalidAnswer("invalid_model_response") from None
