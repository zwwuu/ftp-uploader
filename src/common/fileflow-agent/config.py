"""Parser for the fileflow job config. Standard library only."""
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional

from .context import Context

TRANSPORTS = {"local", "ftp", "sftp"}


class ConfigError(Exception):
    pass


def _validate_transport(transport: str) -> str:
    if transport not in TRANSPORTS:
        raise ConfigError(f"Unknown transport {transport!r}, expected one of {TRANSPORTS}")
    return transport


# ── File ──────────────────────────────────────────────────────────────

@dataclass
class FileConfig:
    directory: str
    name: str
    resolved_directory: str
    resolved_name: str
    resolved_path: Path
    optional: bool = False

    @classmethod
    def from_dict(cls, data: dict, transport: str, ctx: Optional[Context] = None) -> "FileConfig":
        ctx = ctx or Context()
        directory = data["directory"]
        name = data["name"]
        resolved_directory = ctx.render(directory)
        resolved_name = ctx.render(name)
        resolved_path = Path(resolved_directory) / resolved_name
        if transport == "local":
            resolved_path = ctx.resolve_local_path(resolved_path)

        return cls(
            directory=directory,
            name=name,
            resolved_directory=resolved_directory,
            resolved_name=resolved_name,
            resolved_path=resolved_path,
            optional=data.get("optional", False),
        )

    def to_dict(self) -> dict:
        return {
            "directory": self.directory,
            "name": self.name,
            "optional": self.optional,
            "resolved_directory": self.resolved_directory,
            "resolved_name": self.resolved_name,
            "resolved_path": str(self.resolved_path),
        }


# ── Source ────────────────────────────────────────────────────────────

@dataclass
class SourceConfig:
    transport: str
    host: Optional[str] = None
    port: Optional[int] = None
    username: Optional[str] = None
    password: Optional[str] = None
    files: List[FileConfig] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: dict, ctx: Optional[Context] = None) -> "SourceConfig":
        ctx = ctx or Context()
        transport = _validate_transport(data["transport"])

        return cls(
            transport=transport,
            host=data.get("host"),
            port=data.get("port"),
            username=data.get("username"),
            password=data.get("password"),
            files=[FileConfig.from_dict(f, transport, ctx)
                   for f in data["files"]],
        )

    def to_dict(self) -> dict:
        return {
            "transport": self.transport,
            "host": self.host,
            "port": self.port,
            "username": self.username,
            "password": self.password,
            "files": [f.to_dict() for f in self.files],
        }


# ── Staging ───────────────────────────────────────────────────────────

@dataclass
class StagingConfig:
    directory: str
    resolved_path: Path
    transport: str = "local"

    @classmethod
    def from_dict(cls, data: dict, ctx: Optional[Context] = None) -> "StagingConfig":
        ctx = ctx or Context()
        transport = data["directory"]
        if transport != "local":
            raise ConfigError("Staging must use 'local' transport")
        resolved_path = ctx.resolve_local_path(Path(data["directory"]))

        return cls(
            transport=transport,
            directory=data["directory"],
            resolved_path=resolved_path,
        )

    def to_dict(self) -> dict:
        return {
            "transport": self.transport,
            "directory": self.directory,
            "resolved_path": str(self.resolved_path),
        }

# ── Destination ───────────────────────────────────────────────────────

@dataclass
class DestinationConfig:
    transport: str
    directory: str
    resolved_path: Path
    host: Optional[str] = None
    port: Optional[int] = None
    username: Optional[str] = None
    password: Optional[str] = None

    @classmethod
    def from_dict(cls, data: dict, ctx: Optional[Context] = None) -> "DestinationConfig":
        ctx = ctx or Context()
        transport = _validate_transport(data["transport"])
        resolved_path = Path(ctx.render(data["directory"]))
        if transport == "local":
            resolved_path = ctx.resolve_local_path(resolved_path)

        return cls(
            transport=transport,
            directory=data["directory"],
            resolved_path=resolved_path,
            host=data.get("host"),
            port=data.get("port"),
            username=data.get("username"),
            password=data.get("password"),
        )

    def to_dict(self) -> dict:
        return {
            "transport": self.transport,
            "host": self.host,
            "port": self.port,
            "username": self.username,
            "password": self.password,
            "directory": self.directory,
            "resolved_path": str(self.resolved_path),
        }


# ── Top-level ─────────────────────────────────────────────────────────

@dataclass
class AppConfig:
    job: str
    ledger_db: str
    staging: StagingConfig
    source: SourceConfig
    destination: DestinationConfig

    @classmethod
    def from_dict(cls, data: dict, ctx: Optional[Context] = None) -> "AppConfig":
        ctx = ctx or Context()

        return cls(
            job=data["job"],
            ledger_db=data["ledger_db"],
            staging=StagingConfig.from_dict(data["staging"], ctx),
            source=SourceConfig.from_dict(data["source"], ctx),
            destination=DestinationConfig.from_dict(data["destination"], ctx),
        )

    def to_dict(self) -> dict:
        return {
            "job": self.job,
            "ledger_db": self.ledger_db,
            "staging": self.staging.to_dict(),
            "source": self.source.to_dict(),
            "destination": self.destination.to_dict(),
        }
