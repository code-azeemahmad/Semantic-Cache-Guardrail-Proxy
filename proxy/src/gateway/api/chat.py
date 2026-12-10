"""Public OpenAI-compatible routes under /v1 (docs/api.md section 1)."""

from typing import Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel

from gateway.config import Settings
from gateway.providers.models import listed_models

router = APIRouter(prefix="/v1")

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


def _settings(request: Request) -> Settings:
    settings = getattr(request.app.state, "settings", None)
    if not isinstance(settings, Settings):
        raise RuntimeError("app settings missing: build the app with create_app()")
    return settings


@router.get("/models")
async def list_models(request: Request) -> ModelList:
    names = listed_models(_settings(request))
    return ModelList(data=[ModelCard(id=name) for name in names])
