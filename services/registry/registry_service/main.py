"""Node Registry: tracks storage nodes and detects failures from missed heartbeats."""
import os
from datetime import UTC, datetime, timedelta

import httpx
from fastapi import Depends
from prometheus_client import Gauge
from pydantic import BaseModel, Field
from sqlalchemy import BigInteger, DateTime, String, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from dfs_common.db import Database
from dfs_common.web import ApiError, create_service, internal_headers, ok, require_internal

SERVICE = "node-registry"


class Base(DeclarativeBase):
    pass


class Node(Base):
    __tablename__ = "nodes"
    id: Mapped[str] = mapped_column(String(100), primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    base_url: Mapped[str] = mapped_column(String(300))
    last_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(10), index=True)
    used_bytes: Mapped[int] = mapped_column(BigInteger, default=0)


class RegisterIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    base_url: str = Field(pattern=r"^https?://", max_length=300)


class HeartbeatIn(BaseModel):
    used_bytes: int = Field(default=0, ge=0)


def now() -> datetime:
    return datetime.now(UTC)


def as_dict(node: Node) -> dict:
    seen = node.last_seen
    if seen.tzinfo is None:
        seen = seen.replace(tzinfo=UTC)
    return {"id": node.id, "name": node.name, "base_url": node.base_url,
            "status": node.status, "used_bytes": node.used_bytes, "last_seen": seen.isoformat()}


def create_app(database_url: str | None = None, internal_token: str | None = None,
               http: httpx.Client | None = None, run_background: bool = True):
    db = Database(database_url or os.environ["DATABASE_URL"], Base)
    db.init_schema()
    token = internal_token or os.environ["INTERNAL_TOKEN"]
    client = http or httpx.Client(timeout=5)
    timeout = float(os.getenv("HEARTBEAT_TIMEOUT_SECONDS", "15"))
    replication_url = os.getenv("REPLICATION_URL", "http://replication:8000")
    internal = [Depends(require_internal(token))]

    def detect_failures() -> None:
        cutoff = now() - timedelta(seconds=timeout)
        with db.session() as s:
            stale = s.scalars(select(Node.id).where(Node.status == "UP", Node.last_seen < cutoff)).all()
        for node_id in stale:
            with db.session() as s:
                # Conditional update: with 2 replicas only one of them wins and notifies.
                won = s.execute(update(Node).where(
                    Node.id == node_id, Node.status == "UP", Node.last_seen < cutoff
                ).values(status="DOWN")).rowcount == 1
                s.commit()
            if not won:
                continue
            app.state.log.warning("node marked DOWN", extra={"fields": {"node_id": node_id}})
            try:
                client.post(f"{replication_url}/replication/node-down",
                            json={"node_id": node_id},
                            headers=internal_headers(token)).raise_for_status()
            except httpx.HTTPError:
                # The replication service's periodic reconcile will still repair the chunks.
                app.state.log.exception("could not notify replication service")
        refresh_gauges()

    app = create_service(SERVICE, ready_checks={"database": db.ping},
                         background=[(2.0, detect_failures)] if run_background else [])
    nodes_gauge = Gauge("registry_nodes", "Storage nodes by status", ["status"],
                        registry=app.state.registry)

    def refresh_gauges() -> None:
        with db.session() as s:
            statuses = s.scalars(select(Node.status)).all()
        for status in ("UP", "DOWN"):
            nodes_gauge.labels(status).set(statuses.count(status))

    app.state.detect_failures = detect_failures

    @app.post("/nodes/register", status_code=201, dependencies=internal)
    def register(body: RegisterIn):
        for _ in range(2):
            with db.session() as s:
                node = s.get(Node, body.name) or Node(id=body.name, name=body.name, used_bytes=0)
                node.base_url, node.last_seen, node.status = body.base_url, now(), "UP"
                s.add(node)
                try:
                    s.commit()
                except IntegrityError:
                    continue
                app.state.log.info("node registered", extra={"fields": {"node_id": node.id}})
                return ok(SERVICE, as_dict(node), 201)
        raise ApiError(409, "REGISTER_CONFLICT", "Could not register node, retry")

    @app.post("/nodes/{node_id}/heartbeat", dependencies=internal)
    def heartbeat(node_id: str, body: HeartbeatIn | None = None):
        with db.session() as s:
            node = s.get(Node, node_id)
            if not node:
                raise ApiError(404, "NODE_NOT_FOUND", "Node is not registered")
            if node.status == "DOWN":
                app.state.log.info("node recovered", extra={"fields": {"node_id": node_id}})
            node.last_seen, node.status = now(), "UP"
            node.used_bytes = body.used_bytes if body else node.used_bytes
            s.commit()
        return ok(SERVICE, {"id": node_id, "status": "UP"})

    @app.get("/nodes")
    def list_nodes(status: str | None = None):
        query = select(Node).order_by(Node.id)
        if status:
            query = query.where(Node.status == status.upper())
        with db.session() as s:
            nodes = [as_dict(n) for n in s.scalars(query)]
        return ok(SERVICE, {"nodes": nodes})

    return app
