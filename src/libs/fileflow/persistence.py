"""Infrastructure -- persistence: the ledger on SQLAlchemy ORM.

Implements against SQLite.

"""

import json

from sqlalchemy import create_engine, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from libs.logging import log

from .entities import Base, Status, Task


class TaskRepository:
    """TaskRepository on SQLite. One session per operation; the engine
    is created once and disposed on close(). The database file is
    created on first use."""

    def __init__(self, db_url: str):
        self.db_url = db_url
        connect_args = {"check_same_thread": False} if db_url.startswith("sqlite:") else {}
        self.engine = create_engine(self.db_url, connect_args=connect_args)
        Base.metadata.create_all(self.engine)

    def close(self) -> None:
        self.engine.dispose()

    def claim(self, *, task_id: str, job: str) -> bool:
        """Record a new Task. Returns False if this key was already seen."""
        with Session(self.engine) as session:
            session.add(
                Task(
                    task_id=task_id,
                    job=job,
                    status=Status.INITIAL,
                    detail="{}",
                )
            )
            try:
                session.commit()
            except IntegrityError as e:
                session.rollback()
                # Only a duplicate key means "already seen". Any other
                # integrity failure (e.g. NOT NULL) must fail loud.
                if "UNIQUE constraint failed" in str(e):
                    return False
                raise
        return True

    def set_status(self, task_id: str, status: Status, **detail) -> None:
        # Normalize a plain string ("SUCCESS") to the member, and
        # fail loud on a typo: Status("SUCCES") raises ValueError.
        status = Status(status)
        with Session(self.engine) as session:
            row = session.scalar(select(Task).where(Task.task_id == task_id))
            if row is None:
                log.warning("set_status: no such task_id: %s (status %s not recorded)", task_id, status)
                return
            try:
                merged = json.loads(row.detail)
            except (json.JSONDecodeError, TypeError) as _:
                merged = {}
            merged.update(detail)
            row.status = status
            row.detail = json.dumps(merged)
            session.commit()

    def get(self, task_id: str) -> Task | None:
        with Session(self.engine) as session:
            row = session.scalar(select(Task).where(Task.task_id == task_id))
            if row is not None:
                session.expunge(row)
            return row

    def list_by_status(self, status: Status) -> list[Task]:
        with Session(self.engine) as session:
            rows = session.scalars(select(Task).where(Task.status == status).order_by(Task.updated_at)).all()
            session.expunge_all()
            return [r for r in rows]


class NullTaskRepository:
    """TaskRepository with no ledger behind it. Every read answers
    empty (nothing was ever recorded, no key was ever seen) and
    every write is a no-op, so a job configured with a null
    ``ledger_db`` runs without a ledger and without the dedup the
    ledger gives it: every run processes every file again. The app
    calls this exactly like the SQLAlchemy repository, so no run
    path branches on whether a ledger exists."""

    def claim(self, *, task_id: str, job: str) -> bool:
        return True

    def set_status(self, task_id: str, status: Status, **detail) -> None:
        return None

    def get(self, task_id: str) -> Task | None:
        return None

    def list_by_status(self, status: Status) -> list[Task]:
        return []

    def close(self) -> None:
        return None


def build_repository(db_url: str | None = None) -> NullTaskRepository | TaskRepository:
    """The ledger, or nothing"""
    if db_url is None:
        return NullTaskRepository()

    return TaskRepository(db_url)
