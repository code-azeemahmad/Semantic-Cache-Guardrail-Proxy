"""FastAPI app factory. Phase 0 exposes only /healthz; routes arrive from Phase 1."""

from fastapi import FastAPI


def create_app() -> FastAPI:
    app = FastAPI(title="Semantic Cache & Guardrail Proxy")

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    return app


app = create_app()
