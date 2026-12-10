import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import hashlib
import hmac
import logging
import re
import ssl
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
import httpx
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from minio import Minio
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from tokenizers import Tokenizer
from urllib3 import PoolManager, Timeout

from orchestrator.app.contracts import (
    Decision, DependencyUnavailable, DocumentRef, InputTooLarge, Question, Scope,
)
from orchestrator.app.settings import Settings
from orchestrator.checks.documents import verify_document_chunks
from orchestrator.graphs.docs import DEFAULT, HEAVY, DocsPolicy, build_docs_graph
from orchestrator.state.postgres import RunStore
from orchestrator.tools.litellm import LiteLLM
from orchestrator.tools.objects import DocxReader, MinioObjects
from orchestrator.tools.qdrant import QdrantEvidence
from orchestrator.tools.registry import ToolRegistry


logger = logging.getLogger(__name__)
bearer = HTTPBearer(auto_error=False)
chat_deployments: ContextVar[list[str] | None] = ContextVar("chat_deployments", default=None)


async def record_chat_deployment(response: httpx.Response) -> None:
    observed = chat_deployments.get()
    deployment = response.headers.get("x-litellm-model-id")
    if (observed is not None and response.is_success
            and response.request.url.path.endswith("/chat/completions")
            and deployment and re.fullmatch(r"[a-zA-Z0-9._:-]{1,160}", deployment)):
        observed.append(deployment)


@dataclass
class Runtime:
    settings: Settings
    scope: Scope
    tools: ToolRegistry
    runs: RunStore
    graph: object


@asynccontextmanager
async def production_lifespan(app: FastAPI):
    settings = Settings.from_env()
    tls = ssl.create_default_context(cafile=settings.ca_file)
    scope = Scope(settings.tenant, tuple(settings.principals))
    tokenizers = {
        DEFAULT: [
            Tokenizer.from_file(str(settings.default_tokenizer)),
            Tokenizer.from_file(str(settings.reserve_tokenizer)),
        ],
        HEAVY: [Tokenizer.from_file(str(settings.heavy_tokenizer))],
    }

    def token_count(alias: str, payload: str) -> int:
        return max(len(item.encode(payload, add_special_tokens=False).ids) for item in tokenizers[alias])

    async with AsyncExitStack() as stack:
        def http(url: str, headers: dict) -> httpx.AsyncClient:
            return httpx.AsyncClient(
                base_url=url, headers=headers, trust_env=False, verify=tls,
                timeout=settings.upstream_timeout,
            )

        llm_http = await stack.enter_async_context(http(
            settings.litellm_url, {"Authorization": f"Bearer {settings.litellm_key.get_secret_value()}"},
        ))
        llm_http.event_hooks["response"].append(record_chat_deployment)
        qdrant_http = await stack.enter_async_context(http(
            settings.qdrant_url, {"api-key": settings.qdrant_api_key.get_secret_value()},
        ))
        model = LiteLLM(llm_http, settings.embedding_alias, settings.output_tokens)
        evidence = QdrantEvidence(
            qdrant_http, settings.collection, model.embed, settings.retrieval_limit,
            settings.max_document_chunks, settings.vector_name,
        )
        objects = None
        if settings.minio_endpoint:
            minio_http = PoolManager(
                ssl_context=tls, timeout=Timeout(total=settings.upstream_timeout),
            )
            stack.callback(minio_http.clear)
            minio = Minio(
                settings.minio_endpoint, access_key=settings.minio_access_key.get_secret_value(),
                secret_key=settings.minio_secret_key.get_secret_value(),
                secure=True, http_client=minio_http,
            )
            objects = MinioObjects(minio, settings.minio_bucket, settings.max_object_bytes)

        pool = await stack.enter_async_context(AsyncConnectionPool(
            settings.postgres_dsn.get_secret_value(), open=False, min_size=1, max_size=8,
            kwargs={"autocommit": True, "row_factory": dict_row},
        ))
        await pool.wait()
        runs = RunStore(pool)
        checkpoint = AsyncPostgresSaver(pool, serde=JsonPlusSerializer(allowed_msgpack_modules=[]))
        if settings.setup_schema:
            await runs.setup()
            await checkpoint.setup()
        else:
            async with pool.connection() as connection:
                await connection.execute("SELECT id FROM orchestrator_runs LIMIT 0")
                await connection.execute("SELECT thread_id FROM checkpoints LIMIT 0")

        tools = ToolRegistry(evidence, model, objects, DocxReader() if objects else None)
        graph = build_docs_graph(
            tools, scope, DocsPolicy(settings.min_score, settings.min_margin), token_count,
            {
                DEFAULT: min(settings.default_context_tokens, settings.reserve_context_tokens)
                         - settings.output_tokens - 512,
                HEAVY: settings.heavy_context_tokens - settings.output_tokens - 512,
            },
            checkpointer=checkpoint, step_log=runs,
        )
        app.state.runtime = Runtime(settings, scope, tools, runs, graph)
        yield


def authorize(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> Runtime:
    runtime = request.app.state.runtime
    token = credentials.credentials if credentials else ""
    if not hmac.compare_digest(token.encode(), runtime.settings.api_key.get_secret_value().encode()):
        raise HTTPException(401, "invalid_api_key", headers={"WWW-Authenticate": "Bearer"})
    return runtime


def create_app(lifespan=production_lifespan) -> FastAPI:
    app = FastAPI(title="IA Documents Orchestrator", version="0.1.1", lifespan=lifespan)

    @app.get("/health")
    async def health():
        return {"status": "ok", "service": "docs-orchestrator"}

    @app.post("/v1/docs", response_model=Decision)
    async def docs(question: Question, response: Response,
                   runtime: Annotated[Runtime, Depends(authorize)]):
        run_id = str(uuid4())
        await runtime.runs.start(run_id, runtime.scope.tenant)
        deployments: list[str] = []
        context_token = chat_deployments.set(deployments)
        try:
            async with asyncio.timeout(runtime.settings.run_timeout):
                result = await runtime.graph.ainvoke(
                    {"run_id": run_id, "question": question.model_dump(mode="json")},
                    {"configurable": {"thread_id": run_id}},
                )
            decision = Decision.model_validate({
                key: value for key, value in result.items() if key in Decision.model_fields
            })
        except asyncio.CancelledError:
            await runtime.runs.finish(run_id, "failed", reason="run_cancelled")
            raise
        except (InputTooLarge, DependencyUnavailable, TimeoutError) as error:
            status = 413 if isinstance(error, InputTooLarge) else 502
            reason = str(error)
            if isinstance(error, TimeoutError):
                status, reason = 504, "run_timeout"
            await runtime.runs.finish(run_id, "failed", reason=reason)
            raise HTTPException(status, {"reason": reason, "run_id": run_id}) from None
        except Exception as error:
            logger.error("Run %s failed (%s)", run_id, type(error).__name__)
            await runtime.runs.finish(run_id, "failed", reason="internal_error")
            raise HTTPException(500, {"reason": "internal_error", "run_id": run_id}) from None

        finally:
            chat_deployments.reset(context_token)

        if deployments:
            response.headers["X-IA-LLM-Deployments"] = ",".join(dict.fromkeys(deployments))
        await runtime.runs.finish(
            run_id, decision.status, mode=decision.mode, alias=decision.alias,
            signals=decision.signals, reason=decision.reason,
        )
        return decision

    @app.get("/v1/runs/{run_id}")
    async def get_run(run_id: UUID, runtime: Annotated[Runtime, Depends(authorize)]):
        run = await runtime.runs.lookup(str(run_id), runtime.scope.tenant)
        if run is None:
            raise HTTPException(404, "run_not_found")
        return run

    @app.post("/v1/docs/inspect")
    async def inspect_document(ref: DocumentRef, runtime: Annotated[Runtime, Depends(authorize)]):
        if not runtime.tools.objects or not runtime.tools.docx:
            raise HTTPException(503, "document_objects_not_configured")
        try:
            chunks = await runtime.tools.evidence.document(ref, runtime.scope)
            verify_document_chunks(chunks, ref)
            keys = {chunk.object_key for chunk in chunks}
            if len(keys) != 1 or None in keys or not next(iter(keys)).lower().endswith(".docx"):
                raise HTTPException(404, "document_object_not_found")
            content = await runtime.tools.objects.read(next(iter(keys)))
            paragraphs = await asyncio.to_thread(runtime.tools.docx.extract, content)
        except InputTooLarge as error:
            raise HTTPException(413, str(error)) from None
        except DependencyUnavailable as error:
            raise HTTPException(502, str(error)) from None
        return {"paragraphs": len(paragraphs), "sha256": hashlib.sha256(content).hexdigest()}

    return app


app = create_app()
