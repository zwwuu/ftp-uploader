import json
from datetime import datetime
from enum import StrEnum

from sqlalchemy import Enum as SAEnum
from sqlalchemy import Integer, String, Text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class Status(StrEnum):
    """Task lifecycle. A str subclass, so a member compares equal to
    its plain string ("SUCCESS") and serializes to JSON as it --
    the same treatment as manifest Kind. Use the members, never a
    bare string, so a typo is a ValueError instead of a silent
    mismatch."""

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
    status: Mapped[Status] = mapped_column(SAEnum(Status, native_enum=False, validate_strings=True), nullable=False)
    detail: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    created_at: Mapped[str] = mapped_column(
        String, nullable=False, default=lambda: datetime.now().astimezone().isoformat()
    )
    updated_at: Mapped[str] = mapped_column(
        String,
        nullable=False,
        default=lambda: datetime.now().astimezone().isoformat(),
        onupdate=lambda: datetime.now().astimezone().isoformat(),
    )

    def to_dict(self) -> dict:
        try:
            detail = json.loads(self.detail)
        except (json.JSONDecodeError, TypeError) as _:
            detail = {}

        return {
            "id": self.id,
            "task_id": self.task_id,
            "job": self.job,
            "status": self.status.value if isinstance(self.status, Status) else self.status,
            "detail": detail,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }
