from typing import Any

from fastapi import FastAPI
from pydantic import BaseModel

app = FastAPI(title="AI Orchestrator", version="0.1.0")


class ChatRequest(BaseModel):
    prompt: str
    scenario: str = "docs"
    run_id: str | None = None


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "service": "orchestrator"}


@app.post("/v1/chat")
def chat(request: ChatRequest) -> dict[str, Any]:
    """Заглушка: здесь размещается LangGraph-сценарий.

    Реальная реализация вызывает LiteLLM (класс deep/code),
    инструменты через MCP и пишет трейс в Langfuse.
    """
    return {
        "status": "not_implemented",
        "detail": "Сценарий LangGraph подключается на этом месте",
        "scenario": request.scenario,
        "run_id": request.run_id,
    }
