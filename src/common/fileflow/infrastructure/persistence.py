"""Infrastructure -- persistence: the ledger on SQLAlchemy ORM.

Implements the domain's RunRepository port against SQLite. The
table layout is the one Alembic revision 001 creates, so a database
built by ``alembic upgrade head`` and one built here are identical.

``SqlAlchemyRunRepository`` speaks domain objects (Run).
"""

from __future__ import annotations

import json
from pathlib import Path
from datetime import datetime

from sqlalchemy import String, Text, create_engine, select, Integer, func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

from .filesystem import log
from ..domain.entities import STATES, Run


class Run(DeclarativeBase):
    __tablename__ = "runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True,autoincrement=True)
    run_id: Mapped[str] = mapped_column(String, unique=True)
    job: Mapped[str] = mapped_column(String, nullable=False)
    state: Mapped[str] = mapped_column(String, nullable=False)
    detail: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())

class RunRepository:
    """RunRepository on SQLite. One session per operation; the engine
    is created once and disposed on close(). With ``create=False``
    the database file is never created -- a dry run reads the ledger
    (an absent file simply has no rows) without leaving one behind."""

    def __init__(self, db_path: str | Path, *, create: bool = True):
        self.db_path = Path(db_path)
        if create:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.engine = create_engine(
            f"sqlite:///{self.db_path}", connect_args={"check_same_thread": False}
        )
        if create:
            Run.__table__.create(self.engine)

    def close(self) -> None:
        self.engine.dispose()

    def claim(self, *, run_id: str, job: str, idempotency_key: str) -> bool:
        """Record a new run. Returns False if this key was already seen."""
        with Session(self.engine) as session:
            session.add(
                Run(
                    run_id=run_id,
                    job=job,
                    state="RECEIVED",
                    detail="{}",                
                )
            )
            try:
                session.commit()
            except IntegrityError:
                session.rollback()
                return False
        return True

    def set_state(self, run_id: str, state: str, **detail) -> None:
        if state not in STATES:
            raise ValueError(f"unknown state {state!r}")
        with Session(self.engine) as session:
            row = session.get(Run, run_id)
            if row is None:
                log.warning("set_state %s on unknown run %s; ignored", state, run_id)
                return
            merged = json.loads(row.detail)
            merged.update(detail)
            row.state = state
            row.detail = json.dumps(merged)
            session.commit()

    def get(self, run_id: str) -> Run | None:
        with Session(self.engine) as session:
            row = session.get(Run, run_id)
            return row if row is not None else None

    def seen_key(self, idempotency_key: str) -> dict | None:
        with Session(self.engine) as session:
            row = session.scalar(select(Run).where(Run.idempotency_key == idempotency_key))
            return {"run_id": row.run_id, "state": row.state} if row else None

    def list_by_state(self, state: str) -> list[Run]:
        if not self.db_path.exists():
            # A dry-run repository (create=False) on a fresh deploy:
            # no file, no rows -- and querying would create the file.
            return []
        with Session(self.engine) as session:
            rows = session.scalars(
                select(Run).where(Run.state == state).order_by(Run.updated_at)
            ).all()
            return [r for r in rows]


class NullRunRepository:
    """RunRepository with no ledger behind it. Every read answers
    empty (nothing was ever recorded, no key was ever seen) and
    every write is a no-op, so a job configured without ``db_url``
    runs without a ledger and without the dedup the ledger gives
    it: pull re-processes every file on every run. The use cases
    call this exactly like the SQLAlchemy repository, so no run
    path branches on whether a ledger exists."""

    def claim(self, *, run_id: str, job: str) -> bool:
        return True

    def set_state(self, run_id: str, state: str, **detail) -> None:
        return None

    def get(self, run_id: str) -> Run | None:
        return None

    def seen_key(self, idempotency_key: str) -> dict | None:
        return None

    def list_by_state(self, state: str) -> list[Run]:
        return []

    def close(self) -> None:
        return None
