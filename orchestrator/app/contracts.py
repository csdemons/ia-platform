from dataclasses import dataclass
from datetime import date
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints


Identifier = Annotated[str, StringConstraints(min_length=1, max_length=160)]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class InputModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Question(InputModel):
    question: Text = Field(max_length=8_000)
    as_of: date
    document_id: Identifier | None = None
    revision: Identifier | None = None

    def model_post_init(self, __context: object) -> None:
        if (self.document_id is None) != (self.revision is None):
            raise ValueError("document_id and revision must be supplied together")


class DocumentRef(InputModel):
    document_id: Identifier
    revision: Identifier
    as_of: date


class Chunk(InputModel):
    id: Identifier
    document_id: Identifier
    revision: Identifier
    section: Identifier
    page: int = Field(ge=1)
    chunk_index: int = Field(ge=0)
    text: str = Field(min_length=1, max_length=200_000)
    score: float | None = Field(default=None, allow_inf_nan=False)
    document_chunks: int | None = Field(default=None, ge=1)
    object_key: str | None = None


@dataclass(frozen=True)
class Scope:
    tenant: str
    principals: tuple[str, ...]


class SourceRef(InputModel):
    chunk_id: Identifier
    quote: Text = Field(max_length=700)


class ClaimDraft(InputModel):
    text: Text = Field(max_length=1_600)
    citations: list[SourceRef] = Field(min_length=1, max_length=5)


class Draft(InputModel):
    # An empty list means no grounded claim in this model pass.
    claims: list[ClaimDraft] = Field(max_length=24)


class Citation(InputModel):
    chunk_id: Identifier
    document_id: Identifier
    revision: Identifier
    section: Identifier
    page: int
    start: int
    end: int
    quote: str


class Claim(InputModel):
    text: str
    citations: list[Citation]


Outcome = Literal["ok", "no_source", "blocked"]


class Decision(InputModel):
    status: Outcome
    run_id: str
    alias: str | None = None
    signals: list[str] = Field(default_factory=list)
    mode: Literal["rag", "single", "map_reduce"] = "rag"
    claims: list[Claim] = Field(default_factory=list)
    reason: str | None = None


class DependencyUnavailable(Exception):
    """An upstream required for the selected operation could not respond."""


class InputTooLarge(Exception):
    """The available evidence would exceed a configured input or scan limit."""


class InvalidAnswer(Exception):
    """The result cannot be delivered to a caller."""
