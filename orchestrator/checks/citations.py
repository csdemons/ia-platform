import re

from jsonschema import Draft202012Validator
from pydantic import ValidationError

from orchestrator.app.contracts import Chunk, Citation, Claim, Draft, InvalidAnswer


SCHEMA = Draft.model_json_schema()
VALIDATOR = Draft202012Validator(SCHEMA)


def _literal_pattern(quote: str) -> str:
    pieces = []
    for part in re.findall(r"\s+|[^\s]", quote):
        if part.isspace():
            pieces.append(r"\s+")
        elif part in "её":
            pieces.append("[её]")
        elif part in "ЕЁ":
            pieces.append("[ЕЁ]")
        else:
            pieces.append(re.escape(part))
    return "".join(pieces)


def validate_claims(raw: object, chunks: list[Chunk]) -> list[Claim]:
    if not VALIDATOR.is_valid(raw):
        raise InvalidAnswer("invalid_schema")
    try:
        draft = Draft.model_validate(raw, strict=True)
    except ValidationError:
        raise InvalidAnswer("invalid_schema") from None

    by_id = {chunk.id: chunk for chunk in chunks}
    verified = []
    for claim in draft.claims:
        citations = []
        for source in claim.citations:
            chunk = by_id.get(source.chunk_id)
            if chunk is None:
                raise InvalidAnswer("unknown_chunk")
            match = re.search(_literal_pattern(source.quote), chunk.text)
            if match is None:
                raise InvalidAnswer("unverified_quote")
            citations.append(Citation(
                chunk_id=chunk.id,
                document_id=chunk.document_id,
                revision=chunk.revision,
                section=chunk.section,
                page=chunk.page,
                start=match.start(),
                end=match.end(),
                quote=match.group(),
            ))
        verified.append(Claim(text=claim.text, citations=citations))
    return verified
