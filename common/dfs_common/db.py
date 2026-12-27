"""Database helper. Each service passes its own DATABASE_URL."""
import logging
import time

from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import DeclarativeBase, sessionmaker
from sqlalchemy.pool import StaticPool


class Database:
    def __init__(self, url: str, base: type[DeclarativeBase]):
        kwargs: dict = {"pool_pre_ping": True}
        if url.startswith("sqlite"):
            kwargs = {"connect_args": {"check_same_thread": False, "timeout": 30}}
            if url in ("sqlite://", "sqlite:///:memory:"):
                kwargs["poolclass"] = StaticPool
        elif url.startswith("postgresql"):
            kwargs["connect_args"] = {"connect_timeout": 3}
        self.engine = create_engine(url, **kwargs)
        if url.startswith("sqlite"):
            @event.listens_for(self.engine, "connect")
            def _fk(conn, _record):
                conn.execute("PRAGMA foreign_keys=ON")
        self.base = base
        self.session = sessionmaker(self.engine, expire_on_commit=False)

    def init_schema(self, attempts: int = 30) -> None:
        """Create tables, waiting for the database and tolerating a second replica racing us."""
        for attempt in range(attempts):
            try:
                self.base.metadata.create_all(self.engine)
                return
            except SQLAlchemyError:
                if attempt == attempts - 1:
                    raise
                logging.getLogger("db").warning("database not ready, retrying")
                time.sleep(2)

    def ping(self) -> None:
        with self.engine.connect() as conn:
            conn.execute(text("SELECT 1"))
