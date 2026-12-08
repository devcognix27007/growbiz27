from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware

from app import modules
from app.core import db, jobs
from app.core.config import get_settings
from app.llm.gateway import LLMGateway


@asynccontextmanager
async def lifespan(app: FastAPI):
    s = get_settings()
    await db.connect(s.database_url)
    app.state.llm = LLMGateway.from_yaml(s.llm_providers_file)
    jobs.set_llm_source(lambda: app.state.llm)  # inline job runs (GROWBIZ_SYNC_EVENTS=1)
    yield
    await db.close()


def create_app() -> FastAPI:
    s = get_settings()
    app = FastAPI(
        title="GrowBiz API",
        version="0.1.0",
        lifespan=lifespan,
        docs_url=None if s.env == "prod" else "/docs",
        redoc_url=None,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=s.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        resp = await call_next(request)
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["Referrer-Policy"] = "no-referrer"
        if s.env != "dev":
            resp.headers["Strict-Transport-Security"] = "max-age=63072000; includeSubDomains"
        return resp

    modules.load(app)
    return app


app = create_app()
