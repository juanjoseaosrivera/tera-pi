"""Punto de entrada de la API de Tera-pi.

En local:      uv run uvicorn app.main:app --reload --port 8090
Documentación: http://localhost:8090/docs (solo en local)
"""

import logging
from collections.abc import Awaitable, Callable

from fastapi import FastAPI, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.api.routes import auth, health, sessions, tools, webhooks
from app.core.config import get_settings
from app.core.security import untrusted_origin_or_body

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


async def validation_error_without_input(
    _request: Request, exc: RequestValidationError
) -> JSONResponse:
    """Como la respuesta 422 de FastAPI, pero sin devolver lo que se envió.

    Por defecto, FastAPI copia el valor recibido en cada error ("input"). En el registro eso
    devolvería la contraseña en la respuesta.
    """
    errors = [
        {k: v for k, v in error.items() if k not in ("input", "ctx")} for error in exc.errors()
    ]
    return JSONResponse(status_code=422, content={"detail": jsonable_encoder(errors)})


def make_origin_guard(allowed: list[str]):
    """Middleware con la comprobación de `Origin` y JSON para todo `/api/*` (ADR-004, regla 2).

    Las rutas de ElevenLabs (`/tools/*`, `/webhooks/*`) no usan la cookie y quedan fuera:
    tienen su secreto compartido y su firma.
    """

    async def guard(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        if request.url.path.startswith("/api/"):
            rejected = untrusted_origin_or_body(
                request.method,
                request.headers.get("origin"),
                request.headers.get("content-type"),
                allowed,
            )
            if rejected:
                code, detail = rejected
                return JSONResponse(status_code=code, content={"detail": detail})
        return await call_next(request)

    return guard


def create_app() -> FastAPI:
    settings = get_settings()
    is_local = settings.environment == "local"

    app = FastAPI(
        title="Tera-pi API",
        version="0.1.0",
        # En producción no publicamos la documentación interactiva de la API.
        docs_url="/docs" if is_local else None,
        redoc_url=None,
        openapi_url="/openapi.json" if is_local else None,
    )
    # Se añade antes que CORS para quedar por dentro: las preflight (OPTIONS) las responde
    # CORSMiddleware sin llegar aquí.
    app.middleware("http")(make_origin_guard(settings.cors_origin_list))
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origin_list,
        allow_credentials=True,
        allow_methods=["GET", "POST"],
        allow_headers=["Content-Type", "Authorization", "X-Dev-User-Email", "X-Dev-Token"],
    )
    app.add_exception_handler(RequestValidationError, validation_error_without_input)
    app.include_router(auth.router)
    app.include_router(health.router)
    app.include_router(sessions.router)
    app.include_router(tools.router)
    app.include_router(webhooks.router)
    return app


app = create_app()
