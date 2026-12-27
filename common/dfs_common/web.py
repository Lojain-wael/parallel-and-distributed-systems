"""FastAPI application factory used by every service.

Provides the standard JSON envelope, request ids, JSON logs on stdout,
Prometheus metrics, and the /health, /ready and /metrics endpoints.
"""
import contextvars
import json
import logging
import os
import sys
import threading
import time
import uuid
from collections.abc import Callable
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Histogram,
    generate_latest,
)
from starlette.exceptions import HTTPException as StarletteHTTPException

request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="")


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details or {}


class JsonFormatter(logging.Formatter):
    def __init__(self, service: str):
        super().__init__()
        self.service = service

    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"),
            "level": record.levelname,
            "service": self.service,
            "request_id": request_id_var.get() or None,
            "message": record.getMessage(),
        }
        entry.update(getattr(record, "fields", {}))
        if record.exc_info:
            entry["exception"] = self.formatException(record.exc_info)
        return json.dumps(entry)


def setup_logging(service: str) -> logging.Logger:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter(service))
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(os.getenv("LOG_LEVEL", "INFO"))
    # Our middleware writes the access log; silence the duplicates.
    logging.getLogger("uvicorn.access").disabled = True
    logging.getLogger("httpx").setLevel(logging.WARNING)
    return logging.getLogger(service)


def internal_headers(token: str) -> dict[str, str]:
    """Headers for service-to-service calls."""
    headers = {"X-Internal-Token": token}
    if request_id_var.get():
        headers["X-Request-ID"] = request_id_var.get()
    return headers


def require_internal(token: str) -> Callable:
    def check(x_internal_token: str = Header(default="")) -> None:
        if x_internal_token != token:
            raise ApiError(401, "UNAUTHORIZED", "Missing or invalid internal token")

    return check


def ok(service: str, data: Any, status: int = 200) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={
            "success": True,
            "data": data,
            "meta": {"service": service, "request_id": request_id_var.get()},
        },
    )


def fail(service: str, status: int, code: str, message: str, details: dict | None = None):
    return JSONResponse(
        status_code=status,
        content={
            "success": False,
            "error": {"code": code, "message": message, "details": details or {}},
            "meta": {"service": service, "request_id": request_id_var.get()},
        },
    )


def create_service(
    name: str,
    ready_checks: dict[str, Callable[[], None]],
    background: list[tuple[float, Callable[[], None]]] | None = None,
) -> FastAPI:
    """Build an app.

    ready_checks: name -> function that raises if the dependency is unavailable.
    background:   (interval_seconds, function) pairs run in daemon threads.
    """
    log = setup_logging(name)
    registry = CollectorRegistry()
    requests_total = Counter(
        "http_requests_total", "HTTP requests",
        ["service", "method", "path", "status"], registry=registry,
    )
    duration = Histogram(
        "http_request_duration_seconds", "HTTP request latency",
        ["service", "method", "path"], registry=registry,
        buckets=(0.01, 0.05, 0.1, 0.25, 0.5, 1, 2, 3, 5, 10),
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        stop = threading.Event()

        def loop(interval: float, job: Callable[[], None]) -> None:
            while not stop.is_set():
                try:
                    job()
                except Exception:
                    log.exception("background job failed", extra={"fields": {"job": job.__name__}})
                stop.wait(interval)

        for interval, job in background or []:
            threading.Thread(target=loop, args=(interval, job), daemon=True).start()
        log.info("service started")
        yield
        stop.set()

    app = FastAPI(title=name, version="1.0.0", lifespan=lifespan)
    app.state.registry = registry
    app.state.log = log

    @app.middleware("http")
    async def observe(request: Request, call_next):
        rid = request.headers.get("X-Request-ID") or str(uuid.uuid4())
        token = request_id_var.set(rid)
        start = time.perf_counter()
        status = 500
        try:
            try:
                response = await call_next(request)
            except Exception:
                log.exception("unhandled error")
                response = fail(name, 500, "INTERNAL_ERROR", "Unexpected server error")
            status = response.status_code
            response.headers["X-Request-ID"] = rid
            return response
        finally:
            elapsed = time.perf_counter() - start
            route = request.scope.get("route")
            path = getattr(route, "path", "unmatched")
            requests_total.labels(name, request.method, path, str(status)).inc()
            duration.labels(name, request.method, path).observe(elapsed)
            if path not in ("/health", "/ready", "/metrics"):
                log.info("request", extra={"fields": {
                    "method": request.method, "path": request.url.path,
                    "status": status, "duration_ms": round(elapsed * 1000, 1)}})
            request_id_var.reset(token)

    @app.exception_handler(ApiError)
    async def api_error(_request: Request, exc: ApiError):
        return fail(name, exc.status, exc.code, exc.message, exc.details)

    @app.exception_handler(RequestValidationError)
    async def validation_error(_request: Request, exc: RequestValidationError):
        errors = [{"field": ".".join(map(str, e["loc"])), "message": e["msg"]} for e in exc.errors()]
        return fail(name, 422, "VALIDATION_ERROR", "Invalid request", {"errors": errors})

    @app.exception_handler(StarletteHTTPException)
    async def http_error(_request: Request, exc: StarletteHTTPException):
        return fail(name, exc.status_code, "HTTP_ERROR", str(exc.detail))

    @app.get("/health", tags=["ops"])
    def health():
        return ok(name, {"status": "healthy"})

    @app.get("/ready", tags=["ops"])
    def ready():
        failed = {}
        for check_name, check in ready_checks.items():
            try:
                check()
            except Exception as exc:
                failed[check_name] = type(exc).__name__
        if failed:
            return fail(name, 503, "NOT_READY", "Dependency unavailable", failed)
        return ok(name, {"status": "ready"})

    @app.get("/metrics", tags=["ops"])
    def metrics():
        return Response(generate_latest(registry), media_type=CONTENT_TYPE_LATEST)

    return app
