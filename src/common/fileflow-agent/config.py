"""Parser for the fileflow job config. Standard library only."""
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional

from common.utils import exe_dir
from .context import Context

TRANSPORTS = {"local", "ftp", "sftp"}


class ConfigError(Exception):
    pass


@dataclass
class FileConfig:
    directory: str
    name: str
    resolved_directory: str
    resolved_name: str
    resolved_path: Path  # directory + name (derived, not part of to_dict)
    optional: bool = False

    @classmethod
    def from_dict(cls, data: dict, transport: str, ctx: Optional[Context] = None) -> FileConfig:
        directory = data["directory"]
        name = data["name"]
        resolved_directory = data["directory"]
        resolved_name = data["name"]

        if ctx is not None:
            resolved_directory = ctx.render(directory)
            resolved_name = ctx.render(name)

        resolved_path = Path(resolved_directory / resolved_name)
        if transport == "local" and not resolved_path.is_absolute():
            resolved_path = Path(exe_dir() / resolved_path)
            if ctx is not None:
                resolved_path = Path(ctx.render(resolved_path)).resolve()

        return cls(
            directory=directory,
            name=name,
            resolved_directory=resolved_directory,
            resolved_name=resolved_name,
            resolved_path=resolved_path,
            optional=data["optional"],
        )

    def to_dict(self) -> dict:
        return {
            "directory": self.directory,
            "name": self.name,
            "optional": self.optional,
            "resolved_directory": self.resolved_directory,
            "resolved_name": self.resolved_name,
            "resolved_path": self.resolved_path,
        }


@dataclass
class SourceConfig:
    transport: str
    host: Optional[str] = None
    port: Optional[int] = None
    username: Optional[str] = None
    password: Optional[str] = None
    files: List[FileConfig] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: dict, ctx: Optional[Context] = None) -> SourceConfig:
        transport = data["transport"]
        return cls(
            transport=transport,
            host=data.get("host"),
            port=data.get("port"),
            username=data.get("username"),
            password=data.get("password"),
            files=[
                FileConfig.from_dict(f, transport, ctx)
                for f in data["files"]
            ],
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


@dataclass
class StagingConfig:
    transport: str
    directory: str
    resolved_path: Path

    @classmethod
    def from_dict(cls, data: dict, ctx: Optional[Context] = None) -> StagingConfig:
        transport = data['transport']
        if transport == "local":
            resolved_path = Path(exe_dir() / data["directory"])

            if ctx is None:
                resolved_path = Path(ctx.render(resolved_path)).resolve()
        else:
            raise ConfigError(f"Unknown transport {transport!r}")

        return cls(
            transport=transport,
            directory=data["directory"],
            resolved_path=resolved_path
        )

    def to_dict(self) -> dict:
        return {
            "transport": self.transport,
            "directory": self.directory,
            "resolved_path": self.resolved_path
        }


@dataclass
class DestinationConfig:
    transport: str
    directory: str
    resolved_path: Path
    host: Optional[str] = None
    port: Optional[int] = None
    username: Optional[str] = None

    @classmethod
    def from_dict(cls, data: dict, ctx: Optional[Context] = None, ) -> DestinationConfig:
        transport = data["transport"]
        resolved_path = Path(data["directory"])

        if transport == "local":
            resolved_path = Path(exe_dir() / data["directory"])

            if ctx is None:
                resolved_path = Path(ctx.render(resolved_path)).resolve()

        return cls(
            transport=transport,
            directory=data["directory"],
            resolved_path=resolved_path,
            host=data.get("host"),
            port=data.get("port"),
            username=data.get("username"),
        )

    def to_dict(self) -> dict:
        return {
            "transport": self.transport,
            "host": self.host,
            "port": self.port,
            "username": self.username,
            "directory": self.directory,
            "resolved_path": self.resolved_path,
        }


@dataclass
class AppConfig:
    job: str
    ledger_db: str  # absolute, local
    staging: StagingConfig
    source: SourceConfig
    destination: DestinationConfig

    @classmethod
    def from_dict(cls, data: dict) -> AppConfig:
        return cls(
            job=data["job"],
            ledger_db=data["ledger_db"],
            staging=StagingConfig.from_dict(data["staging_dir"]),
            source=SourceConfig.from_dict(data["source"]),
            destination=DestinationConfig.from_dict(data["destination"]),
        )

    def to_dict(self) -> dict:
        return {
            "job": self.job,
            "ledger_db": self.ledger_db,
            "staging": self.staging.to_dict(),
            "source": self.source.to_dict(),
            "destination": self.destination.to_dict(),
        }
