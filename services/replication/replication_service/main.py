"""Replication service: placement, re-replication after failures, and integrity checks."""
import hashlib
import os
from datetime import UTC, datetime, timedelta

import httpx
from fastapi import BackgroundTasks, Depends
from prometheus_client import Counter, Gauge
from pydantic import BaseModel, Field
from sqlalchemy import DateTime, Integer, String, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from dfs_common.db import Database
from dfs_common.web import ApiError, create_service, internal_headers, ok, require_internal

SERVICE = "replication-service"


class Base(DeclarativeBase):
    pass


class Policy(Base):
    __tablename__ = "replication_policies"
    id: Mapped[int] = mapped_column(primary_key=True)
    default_factor: Mapped[int] = mapped_column(Integer)


class Task(Base):
    __tablename__ = "replication_tasks"
    id: Mapped[int] = mapped_column(primary_key=True)
    chunk_id: Mapped[int] = mapped_column(Integer, index=True)
    source_node: Mapped[str] = mapped_column(String(100))
    target_node: Mapped[str] = mapped_column(String(100))
    status: Mapped[str] = mapped_column(String(10), index=True)  # PENDING RUNNING DONE FAILED
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # Equals chunk_id while the task is open and NULL afterwards. Being UNIQUE, it stops
    # two replicas of this service from scheduling the same repair twice.
    active_chunk: Mapped[int | None] = mapped_column(Integer, unique=True, nullable=True)


class PlanIn(BaseModel):
    chunk_id: int
    size: int = Field(ge=0)
    count: int | None = Field(default=None, ge=1, le=20)
    exclude: list[str] = []


class NodeDownIn(BaseModel):
    node_id: str


def now() -> datetime:
    return datetime.now(UTC)


def create_app(database_url: str | None = None, internal_token: str | None = None,
               http: httpx.Client | None = None, run_background: bool = True):
    db = Database(database_url or os.environ["DATABASE_URL"], Base)
    db.init_schema()
    token = internal_token or os.environ["INTERNAL_TOKEN"]
    client = http or httpx.Client(timeout=10)
    registry_url = os.getenv("REGISTRY_URL", "http://registry:8000")
    metadata_url = os.getenv("METADATA_URL", "http://metadata:8000")
    default_factor = int(os.getenv("REPLICATION_FACTOR", "2"))
    max_attempts = int(os.getenv("MAX_TASK_ATTEMPTS", "5"))
    interval = float(os.getenv("RECONCILE_INTERVAL_SECONDS", "10"))

    with db.session() as s:
        if not s.get(Policy, 1):
            s.add(Policy(id=1, default_factor=default_factor))
            try:
                s.commit()
            except IntegrityError:
                s.rollback()

    def factor() -> int:
        with db.session() as s:
            return s.get(Policy, 1).default_factor

    def get_data(url: str, **kwargs) -> dict:
        reply = client.get(url, headers=internal_headers(token), **kwargs)
        reply.raise_for_status()
        return reply.json()["data"]

    def up_nodes() -> dict[str, dict]:
        nodes = get_data(f"{registry_url}/nodes", params={"status": "UP"})["nodes"]
        return {n["id"]: n for n in nodes}

    def all_chunks() -> list[dict]:
        return get_data(f"{metadata_url}/chunks")["chunks"]

    def set_replicas(chunk_id: int, nodes: list[str]) -> httpx.Response:
        return client.put(f"{metadata_url}/chunks/{chunk_id}/replicas",
                          json={"node_ids": nodes}, headers=internal_headers(token))

    def delete_object(base_url: str, chunk_id: int) -> None:
        try:
            client.delete(f"{base_url}/objects/{chunk_id}", headers=internal_headers(token))
        except httpx.HTTPError:
            app.state.log.warning("could not delete object", extra={"fields": {"chunk_id": chunk_id}})

    def add_task(chunk_id: int, source: str, target: str) -> bool:
        with db.session() as s:
            s.add(Task(chunk_id=chunk_id, source_node=source, target_node=target,
                       status="PENDING", attempts=0, created_at=now(), updated_at=now(),
                       active_chunk=chunk_id))
            try:
                s.commit()
            except IntegrityError:
                return False
        return True

    def reconcile() -> int:
        """Compare every chunk's live replicas with the replication factor."""
        nodes = up_nodes()
        chunks = all_chunks()
        wanted = factor()
        under, created = 0, 0
        load = {node_id: n["used_bytes"] for node_id, n in nodes.items()}
        for chunk in chunks:
            live = [n for n in chunk["nodes"] if n in nodes]
            if len(live) < wanted:
                under += 1
                spare = sorted((n for n in nodes if n not in live), key=lambda n: (load[n], n))
                if live and spare:  # one repair per chunk at a time
                    if add_task(chunk["chunk_id"], live[0], spare[0]):
                        created += 1
                        load[spare[0]] += chunk["size"]
            elif len(live) > wanted:
                extra = sorted(live, key=lambda n: (load[n], n))[wanted:]
                keep = [n for n in chunk["nodes"] if n not in extra]
                if set_replicas(chunk["chunk_id"], keep).status_code == 200:
                    for node_id in extra:
                        delete_object(nodes[node_id]["base_url"], chunk["chunk_id"])
        under_gauge.set(under)
        return created

    def claim() -> Task | None:
        stale = now() - timedelta(seconds=60)
        with db.session() as s:
            # A RUNNING task whose pod died goes back to the queue.
            s.execute(update(Task).where(Task.status == "RUNNING", Task.updated_at < stale)
                      .values(status="PENDING"))
            s.commit()
            for task in s.scalars(select(Task).where(Task.status == "PENDING")
                                  .order_by(Task.updated_at).limit(10)).all():
                won = s.execute(update(Task).where(Task.id == task.id, Task.status == "PENDING")
                                .values(status="RUNNING", updated_at=now(),
                                        attempts=Task.attempts + 1)).rowcount == 1
                s.commit()
                if won:
                    s.refresh(task)
                    return task
        return None

    def finish(task_id: int, status: str) -> None:
        with db.session() as s:
            task = s.get(Task, task_id)
            task.status, task.updated_at = status, now()
            if status != "PENDING":
                task.active_chunk = None
            s.commit()
        tasks_total.labels(status).inc()

    def execute(task: Task) -> None:
        nodes = up_nodes()
        reply = client.get(f"{metadata_url}/chunks/{task.chunk_id}/replicas",
                           headers=internal_headers(token))
        if reply.status_code == 404:  # file was deleted meanwhile
            return finish(task.id, "DONE")
        reply.raise_for_status()
        chunk = reply.json()["data"]
        live = [n for n in chunk["nodes"] if n in nodes]
        if task.target_node in live or len(live) >= factor():
            return finish(task.id, "DONE")
        if task.target_node not in nodes:  # target died; reconcile will pick another
            return finish(task.id, "FAILED")
        data = None
        for source in sorted(live, key=lambda n: n != task.source_node):
            got = client.get(f"{nodes[source]['base_url']}/objects/{task.chunk_id}",
                             headers=internal_headers(token))
            if got.status_code == 200 and hashlib.sha256(got.content).hexdigest() == chunk["hash"]:
                data = got.content
                break
        if data is None:
            raise RuntimeError("no readable source replica")
        target_url = nodes[task.target_node]["base_url"]
        client.put(f"{target_url}/objects/{task.chunk_id}", content=data,
                   headers={**internal_headers(token), "X-Chunk-Hash": chunk["hash"]}
                   ).raise_for_status()
        updated = set_replicas(task.chunk_id, live + [task.target_node])
        if updated.status_code == 404:
            delete_object(target_url, task.chunk_id)
            return finish(task.id, "DONE")
        updated.raise_for_status()
        app.state.log.info("chunk re-replicated", extra={"fields": {
            "chunk_id": task.chunk_id, "target": task.target_node}})
        finish(task.id, "DONE")

    def run_tasks(limit: int = 100) -> None:
        for _ in range(limit):
            task = claim()
            if not task:
                return
            try:
                execute(task)
            except Exception:
                app.state.log.exception("replication task failed",
                                        extra={"fields": {"task_id": task.id}})
                finish(task.id, "FAILED" if task.attempts >= max_attempts else "PENDING")
                return  # back off until the next cycle

    def repair() -> None:
        reconcile()
        run_tasks()

    def repair_quietly() -> None:
        try:
            repair()
        except Exception:
            app.state.log.exception("repair failed; the periodic reconcile will retry")

    app = create_service(SERVICE, ready_checks={"database": db.ping},
                         background=[(interval, repair)] if run_background else [])
    under_gauge = Gauge("under_replicated_chunks", "Chunks below the replication factor",
                        registry=app.state.registry)
    tasks_total = Counter("replication_tasks_total", "Replication task outcomes", ["status"],
                          registry=app.state.registry)
    app.state.repair = repair
    internal = [Depends(require_internal(token))]

    @app.post("/replication/plan", dependencies=internal)
    def plan(body: PlanIn):
        try:
            nodes = up_nodes()
        except httpx.HTTPError:
            raise ApiError(503, "DEPENDENCY_UNAVAILABLE", "Node registry unreachable") from None
        candidates = [n for n in nodes if n not in body.exclude]
        if not candidates:
            raise ApiError(503, "NO_STORAGE_AVAILABLE", "No healthy storage node")
        # Least used first; hashing with the chunk id spreads ties across the nodes.
        candidates.sort(key=lambda n: (
            nodes[n]["used_bytes"],
            hashlib.sha256(f"{body.chunk_id}:{n}".encode()).hexdigest()))
        targets = candidates[: body.count or factor()]
        return ok(SERVICE, {"chunk_id": body.chunk_id, "target_nodes": targets})

    @app.post("/replication/node-down", status_code=202, dependencies=internal)
    def node_down(body: NodeDownIn, background: BackgroundTasks):
        app.state.log.warning("node down reported", extra={"fields": {"node_id": body.node_id}})
        background.add_task(repair_quietly)
        return ok(SERVICE, {"node_id": body.node_id, "accepted": True}, 202)

    @app.get("/replication/tasks", dependencies=internal)
    def list_tasks(status: str | None = None, limit: int = 100):
        query = select(Task).order_by(Task.id.desc()).limit(max(1, min(limit, 500)))
        if status:
            query = query.where(Task.status == status.upper())
        with db.session() as s:
            tasks = [{"id": t.id, "chunk_id": t.chunk_id, "source_node": t.source_node,
                      "target_node": t.target_node, "status": t.status, "attempts": t.attempts,
                      "created_at": t.created_at.isoformat()} for t in s.scalars(query)]
        return ok(SERVICE, {"tasks": tasks})

    @app.post("/integrity/check", dependencies=internal)
    def integrity_check(background: BackgroundTasks):
        """Read every replica, drop the corrupt or missing ones, then repair."""
        try:
            nodes = up_nodes()
            chunks = all_chunks()
        except httpx.HTTPError:
            raise ApiError(503, "DEPENDENCY_UNAVAILABLE", "Registry or metadata unreachable") from None
        checked, bad = 0, []
        for chunk in chunks:
            corrupt = []
            for node_id in (n for n in chunk["nodes"] if n in nodes):
                try:
                    got = client.get(f"{nodes[node_id]['base_url']}/objects/{chunk['chunk_id']}",
                                     headers=internal_headers(token))
                except httpx.HTTPError:
                    continue  # unreachable is not the same as corrupt
                if got.status_code not in (200, 404):
                    continue
                checked += 1
                if got.status_code == 404 or hashlib.sha256(got.content).hexdigest() != chunk["hash"]:
                    corrupt.append(node_id)
            keep = [n for n in chunk["nodes"] if n not in corrupt]
            # Never remove the last recorded location.
            if corrupt and keep and set_replicas(chunk["chunk_id"], keep).status_code == 200:
                for node_id in corrupt:
                    delete_object(nodes[node_id]["base_url"], chunk["chunk_id"])
            bad += [{"chunk_id": chunk["chunk_id"], "node_id": n} for n in corrupt]
        if bad:
            background.add_task(repair_quietly)
        return ok(SERVICE, {"checked_replicas": checked, "bad_replicas": bad})

    return app
