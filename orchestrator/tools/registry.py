from dataclasses import dataclass
from typing import Protocol

from orchestrator.app.contracts import Chunk, DocumentRef, Question, Scope


class EvidenceTool(Protocol):
    async def search(self, question: Question, scope: Scope) -> list[Chunk]: ...
    async def document(self, ref: DocumentRef, scope: Scope) -> list[Chunk]: ...
    async def sections(self, ref: DocumentRef, sections: list[str], scope: Scope) -> list[Chunk]: ...


class ModelTool(Protocol):
    async def generate(self, alias: str, instruction: str, payload: str) -> object: ...


class ObjectTool(Protocol):
    async def read(self, key: str) -> bytes: ...


class DocxTool(Protocol):
    def extract(self, content: bytes) -> list[str]: ...


@dataclass(frozen=True)
class ToolRegistry:
    evidence: EvidenceTool
    model: ModelTool
    objects: ObjectTool | None = None
    docx: DocxTool | None = None
