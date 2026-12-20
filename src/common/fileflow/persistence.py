"""Ledger persistence for flat FileFlow.

The ledger is SQLAlchemy-backed, normally SQLite. A task claim is a
lease: only the owner token holding an unexpired lease may move the
task, terminal states release the lease, and an expired incomplete
task may be reclaimed.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from pathlib import Path

from sqlalchemy import create_engine, event, inspect, select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

try:
    from common.logging import log
except ModuleNotFoundError as e:
    if e.name is not None and (e.name == "common" or e.name.startswith("common.")):
        log = logging.getLogger("fileflow")
    else:
        raise

from .entities import Base, Status, Task

DEFAULT_LEASE_SECONDS = 6 * 60 * 60
_INCOMPLETE = (
    Status.INITIAL,
    Status.PROCESSING,
    Status.STAGED,
    Status.UPLOADING,
    Status.FAILED,
)


class LeaseLostError(RuntimeError):
    """The caller does not hold a live lease for the task."""


class TaskNotFoundError(KeyError):
    """A status transition named a task that is not in the ledger."""


class ClaimOutcome(StrEnum):
    ACQUIRED = "ACQUIRED"
    SUCCESS = "SUCCESS"
    IN_PROGRESS = "IN_PROGRESS"


@dataclass(frozen=True)
class ClaimResult:
    outcome: ClaimOutcome
    task_id: str
    status: Status | None = None
    detail: dict | None = None

    @property
    def acquired(self) -> bool:
        return self.outcome == ClaimOutcome.ACQUIRED


def _json_detail(detail: dict) -> str:
    try:
        return json.dumps(detail, sort_keys=True)
    except (TypeError, ValueError) as e:
        raise ValueError(f"Ledger detail must be JSON-serializable: {e}") from e


def normalize_db_url(db_url: str) -> str:
    """Accept a SQLAlchemy URL or a plain SQLite filesystem path."""

    if not isinstance(db_url, str) or not db_url.strip():
        raise ValueError(f"ledger_db must be a non-empty string or null, got {db_url!r}")
    value = db_url.strip()
    if value == ":memory:":
        return "sqlite:///:memory:"
    if "://" in value or value.startswith("sqlite:"):
        return value
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = Path.cwd() / path
    path.parent.mkdir(parents=True, exist_ok=True)
    return f"sqlite:///{path.resolve().as_posix()}"


def _sqlite_file_parent(db_url: str) -> None:
    try:
        url = make_url(db_url)
    except Exception:  # noqa: BLE001 -- create_engine will report the real URL error
        return
    if url.get_backend_name() != "sqlite" or not url.database or url.database == ":memory:":
        return
    Path(url.database).expanduser().parent.mkdir(parents=True, exist_ok=True)


class TaskRepository:
    """Task ledger. One session per operation."""

    def __init__(self, db_url: str):
        self.db_url = normalize_db_url(db_url)
        _sqlite_file_parent(self.db_url)
        is_sqlite = self.db_url.startswith("sqlite:")
        connect_args = {"check_same_thread": False, "timeout": 30} if is_sqlite else {}
        self.engine = create_engine(self.db_url, connect_args=connect_args)
        if is_sqlite:

            @event.listens_for(self.engine, "connect")
            def _sqlite_pragmas(dbapi_connection, _connection_record):
                cursor = dbapi_connection.cursor()
                try:
                    cursor.execute("PRAGMA busy_timeout = 30000")
                    cursor.execute("PRAGMA foreign_keys = ON")
                    if ":memory:" not in self.db_url:
                        cursor.execute("PRAGMA journal_mode = WAL")
                finally:
                    cursor.close()

        Base.metadata.create_all(self.engine)
        self._upgrade_schema()

    def _upgrade_schema(self) -> None:
        """Add lease columns to an existing tasks table in place."""

        inspector = inspect(self.engine)
        if "tasks" not in inspector.get_table_names():
            return
        columns = {column["name"] for column in inspector.get_columns("tasks")}
        additions = {
            "owner_token": "VARCHAR",
            "lease_expires_at": "VARCHAR",
        }
        missing = {name: kind for name, kind in additions.items() if name not in columns}
        if not missing:
            return
        with self.engine.begin() as connection:
            for name, kind in missing.items():
                connection.execute(text(f"ALTER TABLE tasks ADD COLUMN {name} {kind}"))

    def close(self) -> None:
        self.engine.dispose()

    @staticmethod
    def _validate_claim(owner_token: str, lease_seconds: float) -> None:
        if not isinstance(owner_token, str) or not owner_token:
            raise ValueError("owner_token must be a non-empty string")
        if (
            isinstance(lease_seconds, bool)
            or not isinstance(lease_seconds, (int, float))
            or lease_seconds <= 0
        ):
            raise ValueError(f"lease_seconds must be positive, got {lease_seconds!r}")

    def claim(
        self,
        *,
        task_id: str,
        job: str,
        owner_token: str,
        lease_seconds: float = DEFAULT_LEASE_SECONDS,
        detail: dict | None = None,
    ) -> ClaimResult:
        """Acquire the task lease, or report SUCCESS / IN_PROGRESS."""

        self._validate_claim(owner_token, lease_seconds)
        claim_detail = dict(detail or {})
        _json_detail(claim_detail)
        now = datetime.now().astimezone()
        expires = now + timedelta(seconds=float(lease_seconds))

        with Session(self.engine) as session:
            session.add(
                Task(
                    task_id=task_id,
                    job=job,
                    status=Status.INITIAL,
                    detail=_json_detail(claim_detail),
                    owner_token=owner_token,
                    lease_expires_at=expires,
                    created_at=now,
                    updated_at=now,
                )
            )
            try:
                session.commit()
                return ClaimResult(ClaimOutcome.ACQUIRED, task_id, Status.INITIAL, claim_detail)
            except IntegrityError as insert_error:
                session.rollback()
                row = session.scalar(select(Task).where(Task.task_id == task_id))
                if row is None:
                    # Not a duplicate task_id; do not disguise the
                    # original integrity failure as "already seen".
                    raise insert_error
                if row.job != job:
                    raise ValueError(
                        f"Task {task_id} already exists for job {row.job!r}, not {job!r}"
                    ) from insert_error
                existing_status = Status(row.status)
                existing_detail = row.detail_dict()
                if existing_status == Status.SUCCESS:
                    return ClaimResult(
                        ClaimOutcome.SUCCESS, task_id, existing_status, existing_detail
                    )
                if (
                    row.owner_token is not None
                    and row.owner_token != owner_token
                    and row.lease_expires_at is not None
                    and row.lease_expires_at > now
                ):
                    return ClaimResult(
                        ClaimOutcome.IN_PROGRESS, task_id, existing_status, existing_detail
                    )

                merged = {**existing_detail, **claim_detail}
                next_status = (
                    Status.INITIAL if existing_status == Status.FAILED else existing_status
                )
                result = session.execute(
                    update(Task)
                    .where(
                        Task.task_id == task_id,
                        Task.status != Status.SUCCESS,
                        (
                            Task.owner_token.is_(None)
                            | (Task.owner_token == owner_token)
                            | Task.lease_expires_at.is_(None)
                            | (Task.lease_expires_at <= now)
                        ),
                    )
                    .values(
                        status=next_status,
                        detail=_json_detail(merged),
                        owner_token=owner_token,
                        lease_expires_at=expires,
                        updated_at=now,
                    )
                )
                if result.rowcount == 1:
                    session.commit()
                    return ClaimResult(ClaimOutcome.ACQUIRED, task_id, next_status, merged)
                session.rollback()
                row = session.scalar(select(Task).where(Task.task_id == task_id))
                if row is not None and Status(row.status) == Status.SUCCESS:
                    return ClaimResult(
                        ClaimOutcome.SUCCESS, task_id, Status.SUCCESS, row.detail_dict()
                    )
                return ClaimResult(
                    ClaimOutcome.IN_PROGRESS,
                    task_id,
                    Status(row.status) if row is not None else None,
                    row.detail_dict() if row is not None else None,
                )

    def set_status(
        self,
        task_id: str,
        status: Status | str,
        *,
        owner_token: str | None = None,
        lease_seconds: float = DEFAULT_LEASE_SECONDS,
        **detail,
    ) -> None:
        status = Status(status)
        if owner_token is not None:
            self._validate_claim(owner_token, lease_seconds)
        now = datetime.now().astimezone()
        with Session(self.engine) as session:
            row = session.scalar(select(Task).where(Task.task_id == task_id))
            if row is None:
                raise TaskNotFoundError(f"set_status: no such task_id: {task_id}")
            if row.owner_token is not None:
                if owner_token != row.owner_token:
                    raise LeaseLostError(
                        f"Task {task_id} is leased by another owner; status not recorded"
                    )
                if row.lease_expires_at is None or row.lease_expires_at <= now:
                    raise LeaseLostError(f"Task {task_id} lease has expired; status not recorded")
            current = Status(row.status)
            if current == Status.SUCCESS and status != Status.SUCCESS:
                raise ValueError(f"Task {task_id} is SUCCESS and cannot move to {status}")
            merged = row.detail_dict()
            merged.update(detail)
            encoded = _json_detail(merged)
            row.status = status
            row.detail = encoded
            row.updated_at = now
            if status in (Status.SUCCESS, Status.FAILED):
                row.owner_token = None
                row.lease_expires_at = None
            else:
                if owner_token is not None:
                    row.owner_token = owner_token
                row.lease_expires_at = now + timedelta(seconds=float(lease_seconds))
            session.commit()

    def get(self, task_id: str) -> Task | None:
        with Session(self.engine) as session:
            row = session.scalar(select(Task).where(Task.task_id == task_id))
            if row is not None:
                # Load every column before detaching.
                _ = row.to_dict()
                session.expunge(row)
            return row

    def list_by_status(self, status: Status | str) -> list[Task]:
        status = Status(status)
        with Session(self.engine) as session:
            rows = list(
                session.scalars(
                    select(Task).where(Task.status == status).order_by(Task.updated_at, Task.id)
                ).all()
            )
            for row in rows:
                _ = row.to_dict()
            session.expunge_all()
            return rows

    def list_incomplete(self, job: str | None = None) -> list[Task]:
        with Session(self.engine) as session:
            query = select(Task).where(Task.status.in_(_INCOMPLETE))
            if job is not None:
                query = query.where(Task.job == job)
            rows = list(session.scalars(query.order_by(Task.updated_at, Task.id)).all())
            for row in rows:
                _ = row.to_dict()
            session.expunge_all()
            return rows


class NullTaskRepository:
    """No-ledger repository: no dedup, no lease, no resume."""

    def claim(
        self,
        *,
        task_id: str,
        job: str,
        owner_token: str,
        lease_seconds: float = DEFAULT_LEASE_SECONDS,
        detail: dict | None = None,
    ) -> ClaimResult:
        TaskRepository._validate_claim(owner_token, lease_seconds)
        _json_detail(dict(detail or {}))
        return ClaimResult(ClaimOutcome.ACQUIRED, task_id, Status.INITIAL, dict(detail or {}))

    def set_status(
        self,
        task_id: str,
        status: Status | str,
        *,
        owner_token: str | None = None,
        lease_seconds: float = DEFAULT_LEASE_SECONDS,
        **detail,
    ) -> None:
        Status(status)
        if owner_token is not None:
            TaskRepository._validate_claim(owner_token, lease_seconds)
        _json_detail(detail)
        return None

    def get(self, task_id: str) -> Task | None:
        return None

    def list_by_status(self, status: Status | str) -> list[Task]:
        Status(status)
        return []

    def list_incomplete(self, job: str | None = None) -> list[Task]:
        return []

    def close(self) -> None:
        return None


def build_repository(db_url: str | None = None) -> NullTaskRepository | TaskRepository:
    """Build the ledger, or the null repository when ``db_url`` is None."""

    if db_url is None:
        return NullTaskRepository()
    return TaskRepository(db_url)


# Kept for callers that imported the old module-level logger name.
__all__ = [
    "DEFAULT_LEASE_SECONDS",
    "ClaimOutcome",
    "ClaimResult",
    "LeaseLostError",
    "NullTaskRepository",
    "TaskNotFoundError",
    "TaskRepository",
    "build_repository",
    "log",
    "normalize_db_url",
]
