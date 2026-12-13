"""Public OpenAI-compatible routes under /v1 (docs/api.md section 1).

Routes only: the chat pipeline's step order lives in `pipeline/orchestrator.py`, calling the
model in `api/upstream.py`.
"""

from typing import Literal

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response
from pydantic import BaseModel

from gateway.api import app_state
from gateway.api.auth import require_principal
from gateway.api.schemas import ChatCompletionRequest
from gateway.pipeline.orchestrator import run_chat
from gateway.providers.models import listed_models


async def refuse_when_queue_full(request: Request) -> None:
    """ADR-018: while the admission queue is full, refuse before the key is checked.

    `async` with nothing awaited: FastAPI would run a plain `def` in its threadpool, a thread
    hop for every request (the refused ones too) and asyncio state read off the loop."""
    app_state.limiter(request).refuse_when_full()


# Every /v1 route needs a valid client key (401 otherwise). Dependencies run in list order, so
# chat completions check the admission queue first (ADR-018), then the key.
router = APIRouter(prefix="/v1", dependencies=[Depends(require_principal)])
chat_router = APIRouter(
    prefix="/v1", dependencies=[Depends(refuse_when_queue_full), Depends(require_principal)]
)

MODEL_OWNER = "gateway"
MODEL_CREATED = 0  # OpenAI's schema needs an int; aliases have no real creation time


class ModelCard(BaseModel):
    id: str
    object: Literal["model"] = "model"
    created: int = MODEL_CREATED
    owned_by: str = MODEL_OWNER


class ModelList(BaseModel):
    object: Literal["list"] = "list"
    data: list[ModelCard]


@router.get("/models")
async def list_models(request: Request) -> ModelList:
    names = listed_models(app_state.settings(request))
    return ModelList(data=[ModelCard(id=name) for name in names])


@chat_router.post("/chat/completions", response_model=None)
async def create_chat_completion(request: Request, body: ChatCompletionRequest) -> Response:
    return await run_chat(request, body)
