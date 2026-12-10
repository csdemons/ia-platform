from orchestrator.app.contracts import Chunk, DependencyUnavailable, DocumentRef


def verify_document_chunks(chunks: list[Chunk], ref: DocumentRef) -> None:
    if not chunks:
        return
    expected = len(chunks)
    if (
        len({chunk.id for chunk in chunks}) != expected
        or {chunk.chunk_index for chunk in chunks} != set(range(expected))
        or any(
            chunk.document_chunks != expected
            or chunk.document_id != ref.document_id
            or chunk.revision != ref.revision
            for chunk in chunks
        )
    ):
        raise DependencyUnavailable("incomplete_or_inaccessible_document")
