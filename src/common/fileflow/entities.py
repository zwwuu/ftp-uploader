"""Ledger entities for flat FileFlow."""

from __future__ import annotations

import json
from datetime import datetime
from enum import StrEnum

from sqlalchemy import Enum as SAEnum
from sqlalchemy import Integer, String, Text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.types import TypeDecorator


class LocalDateTime(TypeDecorator):
    """Store timezone-aware local datetimes as ISO-8601 strings."""

    impl = String
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect) -> str | None:
        if value is None:
            return None
        if value.tzinfo is None:
            value = value.astimezone()
        return value.isoformat()

    def process_result_value(self, value: str | datetime | None, dialect) -> datetime | None:
        if value is None:
            return None
        if isinstance(value, datetime):
            return value if value.tzinfo is not None else value.astimezone()
        parsed = datetime.fromisoformat(value)
        return parsed if parsed.tzinfo is not None else parsed.astimezone()


class Base(DeclarativeBase):
    pass


class Status(StrEnum):
    """Task lifecycle."""

    INITIAL = "INITIAL"
    PROCESSING = "PROCESSING"
    STAGED = "STAGED"
    UPLOADING = "UPLOADING"
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"


class Task(Base):
    __tablename__ = "tasks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_id: Mapped[str] = mapped_column(String, unique=True, index=True, nullable=False)
    job: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[Status] = mapped_column(
        SAEnum(Status, native_enum=False, validate_strings=True), nullable=False
    )
    detail: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    owner_token: Mapped[str | None] = mapped_column(String, nullable=True)
    lease_expires_at: Mapped[str | None] = mapped_column( nullable=True)
    created_at: Mapped[str] = mapped_column(
         nullable=False, default=lambda: datetime.now().astimezone()
    )
    updated_at: Mapped[str] = mapped_column(
        
        nullable=False,
        default=lambda: datetime.now().astimezone(),
        onupdate=lambda: datetime.now().astimezone(),
    )

    def detail_dict(self) -> dict:
        try:
            detail = json.loads(self.detail)
        except (json.JSONDecodeError, TypeError) as e:
            raise ValueError(f"Corrupt ledger detail JSON for task {self.task_id}: {e}") from e
        if not isinstance(detail, dict):
            raise ValueError(f"Corrupt ledger detail for task {self.task_id}: expected object")
        return detail

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "task_id": self.task_id,
            "job": self.job,
            "status": self.status.value if isinstance(self.status, Status) else self.status,
            "detail": self.detail_dict(),
            "owner_token": self.owner_token,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }
