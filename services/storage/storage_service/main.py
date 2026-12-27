"""Storage Node: keeps chunk bytes on its own volume, sends heartbeats, hosts chaos endpoints."""
import asyncio
import hashlib
import os
import random
import tempfile
from pathlib import Path

import httpx
from fastapi import Depends, Header, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import Response
from prometheus_client import Counter, Gauge
from pydantic import BaseModel, Field
from sqlalchemy import Boolean, Float, Integer, String, delete, func, select
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from dfs_common.db import Database
from dfs_common.web import ApiError, create_service, internal_headers, ok, require_internal

SERVICE = "storage-node"


class Base(DeclarativeBase):
    pass


class StoredObject(Base):
    __tablename__ = "objects"
    chunk_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    path: Mapped[str] = mapped_column(String(500))
    size: Mapped[int] = mapped_column(Integer)
    hash: Mapped[str] = mapped_column(String(64))


class ChaosRule(Base):
    __tablename__ = "chaos_rules"
    id: Mapped[int] = mapped_column(primary_key=True)
    type: Mapped[str] = mapped_column(String(20), unique=True)
    value: Mapped[float] = mapped_column(Float)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)


class LatencyIn(BaseModel):
    latency_ms: int = Field(ge=0, le=30000)


class ErrorRateIn(BaseModel):
    error_rate: float = Field(ge=0, le=1)


def create_app(data_dir: str | None = None, internal_token: str | None = None,
               http: httpx.Client | None = None, run_background: bool = True,
               node_name: str | None = None):
    root = Path(data_dir or os.getenv("DATA_DIR", "/data"))
    chunks_dir = root / "chunks"
    chunks_dir.mkdir(parents=True, exist_ok=True)
    db = Database(f"sqlite:///{root / 'node.db'}", Base)
    db.init_schema()
    token = internal_token or os.environ["INTERNAL_TOKEN"]
    client = http or httpx.Client(timeout=5)
    name = node_name or os.getenv("NODE_NAME", "storage-0")
    base_url = os.getenv("NODE_BASE_URL", f"http://{name}:8000")
    registry_url = os.getenv("REGISTRY_URL", "http://registry:8000")
    max_chunk = int(os.getenv("MAX_CHUNK_BYTES", str(8 * 1024 * 1024)))
    interval = float(os.getenv("HEARTBEAT_INTERVAL_SECONDS", "5"))
    registered = False

    def used_bytes() -> int:
        with db.session() as s:
            return s.scalar(select(func.coalesce(func.sum(StoredObject.size), 0)))

    def heartbeat() -> None:
        nonlocal registered
        headers = internal_headers(token)
        if not registered:
            client.post(f"{registry_url}/nodes/register",
                        json={"name": name, "base_url": base_url},
                        headers=headers).raise_for_status()
            registered = True
        used = used_bytes()
        used_gauge.set(used)
        reply = client.post(f"{registry_url}/nodes/{name}/heartbeat",
                            json={"used_bytes": used}, headers=headers)
        if reply.status_code == 404:  # registry lost its data: register again next tick
            registered = False
        else:
            reply.raise_for_status()

    def check_storage() -> None:
        db.ping()
        with tempfile.TemporaryFile(dir=chunks_dir) as probe:
            probe.write(b"ok")

    app = create_service(SERVICE, ready_checks={"storage": check_storage},
                         background=[(interval, heartbeat)] if run_background else [])
    used_gauge = Gauge("storage_used_bytes", "Bytes of chunk data stored",
                       registry=app.state.registry)
    chaos_counter = Counter("chaos_injected_total", "Injected faults", ["type"],
                            registry=app.state.registry)
    app.state.heartbeat = heartbeat
    internal = Depends(require_internal(token))

    def rules() -> dict[str, float]:
        with db.session() as s:
            rows = s.scalars(select(ChaosRule).where(ChaosRule.enabled))
            return {r.type: r.value for r in rows}

    async def chaos() -> None:
        """Applied to object endpoints only, so probes and heartbeats keep working."""
        active = await run_in_threadpool(rules)
        if active.get("latency"):
            chaos_counter.labels("latency").inc()
            await asyncio.sleep(active["latency"] / 1000)
        if random.random() < active.get("error_rate", 0):
            chaos_counter.labels("error").inc()
            raise ApiError(500, "CHAOS_ERROR", "Injected failure")

    object_deps = [internal, Depends(chaos)]

    def save(chunk_id: int, body: bytes, digest: str) -> None:
        path = chunks_dir / str(chunk_id)
        with tempfile.NamedTemporaryFile(dir=chunks_dir, delete=False) as tmp:
            tmp.write(body)
        os.replace(tmp.name, path)  # atomic: readers never see half a chunk
        with db.session() as s:
            s.merge(StoredObject(chunk_id=chunk_id, path=str(path), size=len(body), hash=digest))
            s.commit()
        used_gauge.set(used_bytes())

    @app.put("/objects/{chunk_id}", status_code=201, dependencies=object_deps)
    async def put_object(chunk_id: int, request: Request, x_chunk_hash: str = Header(default="")):
        body = bytearray()
        async for part in request.stream():
            body.extend(part)
            if len(body) > max_chunk:
                raise ApiError(413, "CHUNK_TOO_LARGE", "Chunk exceeds the size limit")
        digest = hashlib.sha256(body).hexdigest()
        if x_chunk_hash and x_chunk_hash != digest:
            raise ApiError(400, "HASH_MISMATCH", "Chunk was corrupted in transit")
        await run_in_threadpool(save, chunk_id, bytes(body), digest)
        return ok(SERVICE, {"chunk_id": chunk_id, "size": len(body), "hash": digest,
                            "node_id": name}, 201)

    @app.get("/objects/{chunk_id}", dependencies=object_deps)
    def get_object(chunk_id: int):
        with db.session() as s:
            obj = s.get(StoredObject, chunk_id)
        if not obj or not Path(obj.path).exists():
            raise ApiError(404, "CHUNK_NOT_FOUND", "This node does not hold the chunk")
        return Response(Path(obj.path).read_bytes(), media_type="application/octet-stream",
                        headers={"X-Chunk-Hash": obj.hash})

    @app.delete("/objects/{chunk_id}", dependencies=object_deps)
    def delete_object(chunk_id: int):
        with db.session() as s:
            s.execute(delete(StoredObject).where(StoredObject.chunk_id == chunk_id))
            s.commit()
        (chunks_dir / str(chunk_id)).unlink(missing_ok=True)
        used_gauge.set(used_bytes())
        return ok(SERVICE, {"chunk_id": chunk_id, "deleted": True})

    def set_rule(kind: str, value: float) -> dict:
        with db.session() as s:
            rule = s.scalar(select(ChaosRule).where(ChaosRule.type == kind)) or ChaosRule(type=kind)
            rule.value, rule.enabled = value, True
            s.add(rule)
            s.commit()
        app.state.log.warning("chaos enabled", extra={"fields": {"type": kind, "value": value}})
        return {"node_id": name, "type": kind, "value": value}

    @app.post("/chaos/latency", dependencies=[internal])
    def chaos_latency(body: LatencyIn):
        return ok(SERVICE, set_rule("latency", body.latency_ms))

    @app.post("/chaos/error-rate", dependencies=[internal])
    def chaos_error_rate(body: ErrorRateIn):
        return ok(SERVICE, set_rule("error_rate", body.error_rate))

    @app.delete("/chaos", dependencies=[internal])
    def chaos_clear():
        with db.session() as s:
            s.execute(delete(ChaosRule))
            s.commit()
        return ok(SERVICE, {"node_id": name, "cleared": True})

    return app
