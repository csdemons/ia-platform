from contextlib import asynccontextmanager
from datetime import date
import io
import json
from types import SimpleNamespace
import unittest
import zipfile

from fastapi.testclient import TestClient
import httpx
from langgraph.checkpoint.memory import InMemorySaver
from pydantic import SecretStr

from orchestrator.app.contracts import Chunk, DependencyUnavailable, Question, Scope
from orchestrator.app.main import Runtime, create_app
from orchestrator.graphs.docs import DEFAULT, HEAVY, INSTRUCTION, DocsPolicy, build_docs_graph
from orchestrator.tools.litellm import LiteLLM
from orchestrator.tools.objects import DocxReader
from orchestrator.tools.qdrant import QdrantEvidence
from orchestrator.tools.registry import ToolRegistry


SCOPE = Scope("pilot", ("docs",))
DAY = date(2026, 12, 9)


def chunk(id="a", *, text="Ёж   включён в реестр.", score=0.91, document="d",
          section="1", revision="r1", index=0, total=None):
    return Chunk(
        id=id, document_id=document, revision=revision, section=section,
        page=index + 1, chunk_index=index, text=text, score=score,
        object_key="pilot/d/r1.docx", document_chunks=total,
    )


class Evidence:
    def __init__(self, chunks, sections=()):
        self.chunks = list(chunks)
        self.referenced = list(sections)
        self.lookups = []

    async def search(self, question, scope):
        self.lookups.append(("search", scope))
        return self.chunks

    async def document(self, ref, scope):
        self.lookups.append(("document", ref.revision))
        return self.chunks

    async def sections(self, ref, sections, scope):
        self.lookups.append(("sections", ref.revision, sections))
        return self.referenced


class Model:
    def __init__(self, override=None):
        self.calls = []
        self.override = override

    async def generate(self, alias, instruction, payload):
        data = json.loads(payload)
        self.calls.append((alias, data))
        if self.override:
            return self.override(alias, data)
        source = data["sources"][0]
        return {"claims": [{
            "text": "Подтверждённое утверждение.",
            "citations": [{"chunk_id": source["id"], "quote": source["text"][:24]}],
        }]}


class DocsTests(unittest.IsolatedAsyncioTestCase):
    async def run_graph(
        self, evidence, model, text="Проверь реестр", *, document=False, policy=None, limits=None,
    ):
        graph = build_docs_graph(
            ToolRegistry(evidence, model), SCOPE, policy or DocsPolicy(0.7, 0.03),
            lambda _, prompt: len(prompt), limits or {DEFAULT: 20_000, HEAVY: 20_000},
            checkpointer=InMemorySaver(),
        )
        question = Question(
            question=text, as_of=DAY, document_id="d" if document else None,
            revision="r1" if document else None,
        )
        config = {"configurable": {"thread_id": "test"}}
        result = await graph.ainvoke({"question": question.model_dump(mode="json"), "run_id": "test"}, config)
        checkpoint = await graph.aget_state(config)
        self.assertEqual(checkpoint.values["status"], result["status"])
        return result

    async def test_no_source_does_not_call_model(self):
        model = Model()
        response = await self.run_graph(Evidence([chunk(score=0.69)]), model)
        self.assertEqual("no_source", response["status"])
        self.assertEqual([], model.calls)

    async def test_returns_exact_source_and_offsets(self):
        raw = {"claims": [{"text": "Запись найдена.", "citations": [
            {"chunk_id": "a", "quote": "Еж включен в реестр."},
        ]}]}
        model = Model(lambda *_: raw)
        response = await self.run_graph(Evidence([chunk()]), model)
        quote = response["claims"][0]["citations"][0]
        self.assertEqual(DEFAULT, response["alias"])
        self.assertEqual("Ёж   включён в реестр.", quote["quote"])
        self.assertEqual(len(quote["quote"]), quote["end"] - quote["start"])

    async def test_each_signal_can_select_heavy_model(self):
        cases = [
            ("multiple_documents", [chunk(), chunk("b", document="b", score=0.8),
                                    chunk("c", document="c", score=0.71)], "Какие сведения?"),
            ("multiple_revisions", [chunk(), chunk("b", revision="r2", score=0.81)], "Какие сведения?"),
            ("modality", [chunk()], "Обязан ли он это сделать?"),
            ("low_margin", [chunk(), chunk("b", section="2", score=0.9)], "Какие сведения?"),
            ("cross_reference", [chunk(text="См. в соответствии с п. 4.2.")], "Какие сведения?"),
        ]
        for signal, chunks, question in cases:
            with self.subTest(signal=signal):
                evidence = Evidence(chunks, sections=[chunk("ref", section="4.2")])
                model = Model()
                response = await self.run_graph(evidence, model, question)
                self.assertEqual([signal], response["signals"])
                self.assertEqual(HEAVY, model.calls[0][0])
                if signal == "cross_reference":
                    self.assertIn(("sections", "r1", ["4.2"]), evidence.lookups)
                    self.assertEqual({"a", "ref"}, {item["id"] for item in model.calls[0][1]["sources"]})

    async def test_low_score_and_duplicate_evidence_are_excluded(self):
        model = Model()
        response = await self.run_graph(Evidence([
            chunk(), chunk("duplicate", score=0.9), chunk("irrelevant", document="x", score=0.69),
        ]), model)
        self.assertEqual(DEFAULT, response["alias"])
        self.assertEqual(["a"], [item["id"] for item in model.calls[0][1]["sources"]])

    async def test_one_bad_citation_blocks_entire_answer(self):
        for bad in [{"chunk_id": "a", "quote": "Цитата выдумана."},
                    {"chunk_id": "x", "quote": "Ёж"}]:
            with self.subTest(bad=bad):
                model = Model(lambda *_: {"claims": [
                    {"text": "Первое.", "citations": [{"chunk_id": "a", "quote": "Ёж"}]},
                    {"text": "Второе.", "citations": [bad]},
                ]})
                response = await self.run_graph(Evidence([chunk()]), model)
                self.assertEqual("blocked", response["status"])
                self.assertNotIn("claims", response)
                self.assertIsNone(response["draft"])

    async def test_invalid_schema_blocks_answer(self):
        model = Model(lambda *_: {"claims": [{"text": "без цитат"}]})
        response = await self.run_graph(Evidence([chunk()]), model)
        self.assertEqual("invalid_schema", response["reason"])

    async def test_heavy_failure_does_not_switch_to_default(self):
        def broken(*_):
            raise DependencyUnavailable("model_unavailable")

        model = Model(broken)
        with self.assertRaises(DependencyUnavailable):
            await self.run_graph(Evidence([chunk()]), model, "Вправе ли он?")
        self.assertEqual([HEAVY], [alias for alias, _ in model.calls])

    async def test_document_map_calls_and_final_pass(self):
        model = Model()
        chunks = [
            chunk("a", text="Первый пункт. " * 22, index=0, total=2),
            chunk("b", text="Второй пункт. " * 22, index=1, total=2),
        ]
        response = await self.run_graph(
            Evidence(chunks), model, "Вправе ли пользователь это сделать?", document=True,
            policy=DocsPolicy(0.7, 0.03, split_tokens=10),
            limits={DEFAULT: len(INSTRUCTION) + 600, HEAVY: 20_000},
        )
        self.assertEqual("map_reduce", response["mode"])
        self.assertEqual("ok", response["status"])
        self.assertEqual([DEFAULT, DEFAULT, HEAVY], [alias for alias, _ in model.calls])
        self.assertTrue(model.calls[-1][1]["verified_segment_summaries"])

    async def test_paged_document_with_missing_chunks_cannot_produce_a_summary(self):
        model = Model()
        with self.assertRaisesRegex(DependencyUnavailable, "incomplete_or_inaccessible_document"):
            await self.run_graph(Evidence([chunk(total=2)]), model, document=True)
        self.assertEqual([], model.calls)


class AdapterTests(unittest.IsolatedAsyncioTestCase):
    async def test_qdrant_scopes_and_embedding(self):
        async def embed(text):
            self.assertEqual("Запрос", text)
            return [0.1, 0.2]

        def handle(request):
            self.assertEqual("/collections/docs/points/query", request.url.path)
            body = json.loads(request.content)
            self.assertEqual([0.1, 0.2], body["query"])
            must = body["filter"]["must"]
            self.assertIn({"key": "tenant_id", "match": {"value": "pilot"}}, must)
            self.assertIn({"key": "acl_principals", "match": {"any": ["docs"]}}, must)
            self.assertIn({"key": "effective_from", "range": {"lte": DAY.toordinal()}}, must)
            fields = chunk().model_dump(exclude={"id", "score"})
            return httpx.Response(200, json={"result": {"points": [
                {"id": "a", "score": 0.91, "payload": fields},
            ]}})

        async with httpx.AsyncClient(base_url="https://qdrant.test", transport=httpx.MockTransport(handle)) as client:
            qdrant = QdrantEvidence(client, "docs", embed, 10, 200)
            result = await qdrant.search(Question(question="Запрос", as_of=DAY), SCOPE)
        self.assertEqual("a", result[0].id)

    async def test_litellm_passes_json_schema_and_alias(self):
        def handle(request):
            self.assertEqual("/v1/chat/completions", request.url.path)
            body = json.loads(request.content)
            self.assertEqual(HEAVY, body["model"])
            self.assertTrue(body["response_format"]["json_schema"]["strict"])
            return httpx.Response(200, json={"choices": [{
                "finish_reason": "stop", "message": {"content": '{"claims":[]}'},
            }]})

        async with httpx.AsyncClient(base_url="https://gateway.test/v1/", transport=httpx.MockTransport(handle)) as client:
            self.assertEqual({"claims": []}, await LiteLLM(client, "embed", 512).generate(HEAVY, "system", "payload"))

    async def test_docx_reads_paragraphs_from_memory(self):
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w") as archive:
            archive.writestr("word/document.xml",
                '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                '<w:p><w:r><w:t>Регламент</w:t></w:r></w:p></w:document>')
        self.assertEqual(["Регламент"], DocxReader().extract(stream.getvalue()))


class APITests(unittest.TestCase):
    def test_api_denies_unauthenticated_and_returns_graph_status(self):
        class Runs:
            async def start(self, *_):
                pass

            async def finish(self, *_, **__):
                pass

        @asynccontextmanager
        async def lifespan(app):
            model = Model()
            tools = ToolRegistry(Evidence([chunk(score=0.1)]), model)
            graph = build_docs_graph(tools, SCOPE, DocsPolicy(0.7, 0.03),
                                     lambda _, text: len(text), {DEFAULT: 10_000, HEAVY: 10_000})
            app.state.runtime = Runtime(
                SimpleNamespace(api_key=SecretStr("local-test"), run_timeout=2),
                SCOPE, tools, Runs(), graph,
            )
            yield

        with TestClient(create_app(lifespan)) as client:
            body = {"question": "Проверь реестр", "as_of": DAY.isoformat()}
            self.assertEqual(401, client.post("/v1/docs", json=body).status_code)
            result = client.post("/v1/docs", json=body, headers={"Authorization": "Bearer local-test"})
            self.assertEqual(200, result.status_code, result.text)
            self.assertEqual("no_source", result.json()["status"])
