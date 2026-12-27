"""Metadata service: entry point for files. Chunks, hashes, places and reassembles them."""
import hashlib
import os
import tempfile
from datetime import UTC, datetime

import httpx
from fastapi import Depends, File, Header, UploadFile
from fastapi.responses import StreamingResponse
from prometheus_client import Counter
from pydantic import BaseModel, Field
from sqlalchemy import BigInteger, DateTime, ForeignKey, Integer, String, UniqueConstraint, delete, select
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from dfs_common.db import Database
from dfs_common.web import ApiError, create_service, internal_headers, ok, require_internal

SERVICE = "metadata-service"


class Base(DeclarativeBase):
    pass


class FileRecord(Base):
    __tablename__ = "files"
    __table_args__ = {"sqlite_autoincrement": True}
    id: Mapped[int] = mapped_column(primary_key=True)
    owner_id: Mapped[int] = mapped_column(Integer, index=True)
    filename: Mapped[str] = mapped_column(String(255))
    size: Mapped[int] = mapped_column(BigInteger, default=0)
    status: Mapped[str] = mapped_column(String(20), index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC))


class Chunk(Base):
    __tablename__ = "chunks"
    # Ids are never reused, so a stale replica can't be mistaken for a new chunk.
    __table_args__ = (UniqueConstraint("file_id", "chunk_no"), {"sqlite_autoincrement": True})
    id: Mapped[int] = mapped_column(primary_key=True)
    file_id: Mapped[int] = mapped_column(ForeignKey("files.id", ondelete="CASCADE"), index=True)
    chunk_no: Mapped[int] = mapped_column(Integer)
    hash: Mapped[str] = mapped_column(String(64))
    size: Mapped[int] = mapped_column(Integer)


class ChunkLocation(Base):
    __tablename__ = "chunk_locations"
    __table_args__ = (UniqueConstraint("chunk_id", "node_id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    chunk_id: Mapped[int] = mapped_column(ForeignKey("chunks.id", ondelete="CASCADE"), index=True)
    node_id: Mapped[str] = mapped_column(String(100), index=True)


class ReplicasIn(BaseModel):
    node_ids: list[str] = Field(min_length=1, max_length=20)


def create_app(database_url: str | None = None, internal_token: str | None = None,
               http: httpx.Client | None = None):
    db = Database(database_url or os.environ["DATABASE_URL"], Base)
    db.init_schema()
    token = internal_token or os.environ["INTERNAL_TOKEN"]
    client = http or httpx.Client(timeout=10)
    auth_url = os.getenv("AUTH_URL", "http://auth:8000")
    registry_url = os.getenv("REGISTRY_URL", "http://registry:8000")
    replication_url = os.getenv("REPLICATION_URL", "http://replication:8000")
    chunk_size = int(os.getenv("CHUNK_SIZE_BYTES", str(1024 * 1024)))
    factor = int(os.getenv("REPLICATION_FACTOR", "2"))
    max_file = int(os.getenv("MAX_FILE_BYTES", str(200 * 1024 * 1024)))

    app = create_service(SERVICE, ready_checks={"database": db.ping})
    uploads = Counter("files_uploaded_total", "Files uploaded", registry=app.state.registry)
    bytes_in = Counter("uploaded_bytes_total", "Bytes uploaded", registry=app.state.registry)

    # ---- helpers -------------------------------------------------------

    def call(method: str, url: str, **kwargs) -> httpx.Response:
        try:
            return client.request(method, url, **kwargs)
        except httpx.HTTPError as exc:
            raise ApiError(503, "DEPENDENCY_UNAVAILABLE", "A required service is unreachable",
                           {"error": type(exc).__name__}) from None

    def current_user(authorization: str = Header(default="")) -> dict:
        if not authorization:
            raise ApiError(401, "UNAUTHORIZED", "Bearer token required")
        reply = call("GET", f"{auth_url}/auth/verify", headers={"Authorization": authorization})
        if reply.status_code == 401:
            raise ApiError(401, "INVALID_TOKEN", "Token is invalid or expired")
        if reply.status_code != 200:
            raise ApiError(503, "DEPENDENCY_UNAVAILABLE", "Auth service error")
        return reply.json()["data"]

    def node_urls() -> dict[str, str]:
        reply = call("GET", f"{registry_url}/nodes", params={"status": "UP"})
        if reply.status_code != 200:
            raise ApiError(503, "DEPENDENCY_UNAVAILABLE", "Node registry error")
        return {n["id"]: n["base_url"] for n in reply.json()["data"]["nodes"]}

    def owned_file(session, file_id: int, user: dict) -> FileRecord:
        record = session.get(FileRecord, file_id)
        # Same answer for "missing" and "not yours", so ids can't be probed.
        if not record or (record.owner_id != user["user_id"] and user["role"] != "admin"):
            raise ApiError(404, "FILE_NOT_FOUND", "File not found")
        return record

    def replicas_of(session, chunk_ids: list[int]) -> dict[int, list[str]]:
        result: dict[int, list[str]] = {cid: [] for cid in chunk_ids}
        query = select(ChunkLocation).where(ChunkLocation.chunk_id.in_(chunk_ids))
        for loc in session.scalars(query.order_by(ChunkLocation.node_id)):
            result[loc.chunk_id].append(loc.node_id)
        return result

    def file_dict(session, record: FileRecord, detail: bool = False) -> dict:
        chunks = session.scalars(
            select(Chunk).where(Chunk.file_id == record.id).order_by(Chunk.chunk_no)).all()
        data = {"file_id": record.id, "filename": record.filename, "size": record.size,
                "status": record.status, "chunks": len(chunks)}
        if detail:
            where = replicas_of(session, [c.id for c in chunks])
            data["chunk_list"] = [
                {"chunk_id": c.id, "chunk_no": c.chunk_no, "size": c.size, "hash": c.hash,
                 "nodes": where[c.id]} for c in chunks]
        return data

    def place_chunk(chunk_id: int, data: bytes, digest: str) -> list[str]:
        """Write one chunk to `factor` nodes, asking for substitutes if a node fails."""
        stored: list[str] = []
        failed: list[str] = []
        for _ in range(3):
            reply = call("POST", f"{replication_url}/replication/plan",
                         json={"chunk_id": chunk_id, "size": len(data),
                               "count": factor - len(stored), "exclude": stored + failed},
                         headers=internal_headers(token))
            if reply.status_code != 200:
                break
            targets = reply.json()["data"]["target_nodes"]
            urls = node_urls()
            for node_id in targets:
                try:
                    put = client.put(
                        f"{urls[node_id]}/objects/{chunk_id}", content=data,
                        headers={**internal_headers(token), "X-Chunk-Hash": digest})
                    put.raise_for_status()
                    stored.append(node_id)
                except (KeyError, httpx.HTTPError):
                    failed.append(node_id)
                    app.state.log.warning("chunk write failed", extra={
                        "fields": {"chunk_id": chunk_id, "node_id": node_id}})
            if len(stored) >= factor:
                break
        return stored

    def remove_file(file_id: int) -> None:
        with db.session() as s:
            chunk_ids = s.scalars(select(Chunk.id).where(Chunk.file_id == file_id)).all()
            where = replicas_of(s, chunk_ids)
            s.execute(delete(ChunkLocation).where(ChunkLocation.chunk_id.in_(chunk_ids)))
            s.execute(delete(Chunk).where(Chunk.file_id == file_id))
            s.execute(delete(FileRecord).where(FileRecord.id == file_id))
            s.commit()
        try:
            urls = node_urls()
        except ApiError:
            return
        for chunk_id, nodes in where.items():
            for node_id in nodes:
                if node_id in urls:
                    try:
                        client.delete(f"{urls[node_id]}/objects/{chunk_id}",
                                      headers=internal_headers(token))
                    except httpx.HTTPError:
                        app.state.log.warning("orphan chunk left on node", extra={
                            "fields": {"chunk_id": chunk_id, "node_id": node_id}})

    # ---- public API ----------------------------------------------------

    @app.post("/files", status_code=201)
    def upload(file: UploadFile = File(...), user: dict = Depends(current_user)):
        with db.session() as s:
            record = FileRecord(owner_id=user["user_id"], status="UPLOADING",
                                filename=(file.filename or "unnamed")[:255])
            s.add(record)
            s.commit()
            file_id = record.id
        total, count, degraded = 0, 0, False
        try:
            while data := file.file.read(chunk_size):
                total += len(data)
                if total > max_file:
                    raise ApiError(413, "FILE_TOO_LARGE", "File exceeds the size limit")
                digest = hashlib.sha256(data).hexdigest()
                with db.session() as s:
                    chunk = Chunk(file_id=file_id, chunk_no=count, hash=digest, size=len(data))
                    s.add(chunk)
                    s.commit()
                    chunk_id = chunk.id
                nodes = place_chunk(chunk_id, data, digest)
                if not nodes:
                    raise ApiError(503, "NO_STORAGE_AVAILABLE", "No storage node accepted the chunk")
                degraded |= len(nodes) < factor
                with db.session() as s:
                    s.add_all(ChunkLocation(chunk_id=chunk_id, node_id=n) for n in nodes)
                    s.commit()
                count += 1
        except Exception:
            remove_file(file_id)
            raise
        status = "DEGRADED" if degraded else "AVAILABLE"
        with db.session() as s:
            record = s.get(FileRecord, file_id)
            record.size, record.status = total, status
            s.commit()
        uploads.inc()
        bytes_in.inc(total)
        return ok(SERVICE, {"file_id": file_id, "chunks": count, "replication_factor": factor,
                            "status": status}, 201)

    @app.get("/files")
    def list_files(user: dict = Depends(current_user)):
        query = select(FileRecord).order_by(FileRecord.id)
        if user["role"] != "admin":
            query = query.where(FileRecord.owner_id == user["user_id"])
        with db.session() as s:
            return ok(SERVICE, {"files": [file_dict(s, f) for f in s.scalars(query)]})

    @app.get("/files/{file_id}")
    def get_file(file_id: int, user: dict = Depends(current_user)):
        with db.session() as s:
            return ok(SERVICE, file_dict(s, owned_file(s, file_id, user), detail=True))

    @app.get("/files/{file_id}/download")
    def download(file_id: int, user: dict = Depends(current_user)):
        with db.session() as s:
            record = owned_file(s, file_id, user)
            if record.status == "UPLOADING":
                raise ApiError(409, "UPLOAD_IN_PROGRESS", "File is not ready yet")
            info = file_dict(s, record, detail=True)
        urls = node_urls()
        # Assemble and verify everything before sending, so a failure is a clean error.
        spool = tempfile.SpooledTemporaryFile(max_size=16 * 1024 * 1024)
        for chunk in info["chunk_list"]:
            for node_id in chunk["nodes"]:
                if node_id not in urls:
                    continue
                try:
                    reply = client.get(f"{urls[node_id]}/objects/{chunk['chunk_id']}",
                                       headers=internal_headers(token))
                except httpx.HTTPError:
                    continue
                if (reply.status_code == 200
                        and hashlib.sha256(reply.content).hexdigest() == chunk["hash"]):
                    spool.write(reply.content)
                    break
            else:
                spool.close()
                raise ApiError(503, "CHUNK_UNAVAILABLE", "No healthy replica for a chunk",
                               {"chunk_id": chunk["chunk_id"]})
        spool.seek(0)
        safe = "".join(c if c.isascii() and c.isprintable() and c not in '"\\' else "_"
                       for c in info["filename"])

        def body():
            with spool:
                while part := spool.read(64 * 1024):
                    yield part

        return StreamingResponse(body(), media_type="application/octet-stream", headers={
            "Content-Disposition": f'attachment; filename="{safe}"',
            "Content-Length": str(info["size"])})

    @app.delete("/files/{file_id}")
    def delete_file(file_id: int, user: dict = Depends(current_user)):
        with db.session() as s:
            owned_file(s, file_id, user)
        remove_file(file_id)
        return ok(SERVICE, {"file_id": file_id, "deleted": True})

    # ---- used by the Replication service --------------------------------

    internal = [Depends(require_internal(token))]

    @app.get("/chunks", dependencies=internal)
    def all_chunks():
        query = (select(Chunk).join(FileRecord, FileRecord.id == Chunk.file_id)
                 .where(FileRecord.status != "UPLOADING").order_by(Chunk.id))
        with db.session() as s:
            chunks = s.scalars(query).all()
            where = replicas_of(s, [c.id for c in chunks])
        return ok(SERVICE, {"chunks": [
            {"chunk_id": c.id, "hash": c.hash, "size": c.size, "nodes": where[c.id]}
            for c in chunks]})

    @app.get("/chunks/{chunk_id}/replicas", dependencies=internal)
    def get_replicas(chunk_id: int):
        with db.session() as s:
            chunk = s.get(Chunk, chunk_id)
            if not chunk:
                raise ApiError(404, "CHUNK_NOT_FOUND", "Chunk not found")
            nodes = replicas_of(s, [chunk_id])[chunk_id]
        return ok(SERVICE, {"chunk_id": chunk_id, "hash": chunk.hash, "size": chunk.size,
                            "nodes": nodes})

    @app.put("/chunks/{chunk_id}/replicas", dependencies=internal)
    def put_replicas(chunk_id: int, body: ReplicasIn):
        nodes = sorted(set(body.node_ids))
        with db.session() as s:
            if not s.get(Chunk, chunk_id):
                raise ApiError(404, "CHUNK_NOT_FOUND", "Chunk not found")
            s.execute(delete(ChunkLocation).where(ChunkLocation.chunk_id == chunk_id))
            s.add_all(ChunkLocation(chunk_id=chunk_id, node_id=n) for n in nodes)
            s.commit()
        return ok(SERVICE, {"chunk_id": chunk_id, "nodes": nodes})

    return app
