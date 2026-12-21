"""Parser for the fileflow job config. Standard library only."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from .context import Context
from .transport import TransportKind


class ConfigError(Exception):
    pass


def _parse_transport(value) -> TransportKind:
    try:
        return TransportKind(value)
    except ValueError:
        raise ConfigError(f"Unknown transport {value!r}, expected one of {[m.value for m in TransportKind]}") from None


def _required(data: dict, key: str, where: str):
    if key not in data:
        raise ConfigError(f"{where}: missing required key: {key!r}")
    return data[key]


# ── File ──────────────────────────────────────────────────────────────


@dataclass
class FileConfig:
    path: str
    resolved_path: Path | PurePosixPath
    optional: bool = False

    @classmethod
    def from_dict(cls, data: dict, transport: TransportKind, ctx: Context | None = None) -> FileConfig:
        ctx = ctx or Context()
        path = _required(data, "path", "FileConfig")
        if transport == TransportKind.LOCAL:
            resolved_path: Path | PurePosixPath = ctx.resolve_local_path(Path(path))
        else:
            resolved_path = PurePosixPath(ctx.render(path))

        return cls(
            path=path,
            resolved_path=resolved_path,
            optional=data.get("optional", False),
        )

    def to_dict(self) -> dict:
        return {
            "path": self.path,
            "resolved_path": str(self.resolved_path),
            "optional": self.optional,
        }


@dataclass
class DirectoryConfig:
    path: str
    resolved_path: Path | PurePosixPath
    optional: bool = False

    @classmethod
    def from_dict(cls, data: dict, transport: TransportKind, ctx: Context | None = None) -> DirectoryConfig:
        ctx = ctx or Context()
        path = _required(data, "path", "DirectoryConfig")
        if transport == TransportKind.LOCAL:
            resolved_path: Path | PurePosixPath = ctx.resolve_local_path(Path(path))
        else:
            resolved_path = PurePosixPath(ctx.render(path))

        return cls(
            path=path,
            resolved_path=resolved_path,
            optional=data.get("optional", False),
        )

    def to_dict(self) -> dict:
        return {
            "path": self.path,
            "resolved_path": str(self.resolved_path),
            "optional": self.optional,
        }


# ── Source ────────────────────────────────────────────────────────────


@dataclass
class SourceConfig:
    transport: TransportKind
    host: str | None = None
    port: int | None = None
    username: str | None = None
    password: str | None = None
    key_filename: str | None = None
    files: list[FileConfig] = field(default_factory=list)
    directories: list[DirectoryConfig] = field(default_factory=list)
    generator: str | None = None
    generator_args: list[str] = field(default_factory=list)
    download_manifest: bool = False

    @classmethod
    def from_dict(cls, data: dict, ctx: Context | None = None) -> SourceConfig:
        ctx = ctx or Context()
        transport = _parse_transport(_required(data, "transport", "SourceConfig"))
        if "directory" in data:
            # The singular key was replaced by "directories" (a list).
            # Unknown keys are otherwise tolerated, so a stale
            # "directory" would be silently dropped -- fail loud here.
            raise ConfigError("SourceConfig: 'directory' was replaced by 'directories' (a list)")
        port = data.get("port")
        if port is not None and (isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535):
            raise ConfigError("SourceConfig: port must be an int in range 1-65535")
        if "files" not in data and "directories" not in data:
            raise ConfigError("SourceConfig: at least one of 'files' and 'directories' is required")
        files = [FileConfig.from_dict(f, transport, ctx) for f in data.get("files", [])]
        directories = [DirectoryConfig.from_dict(d, transport, ctx) for d in data.get("directories", [])]
        generator = data.get("generator")
        if generator is not None:
            if transport != TransportKind.LOCAL:
                raise ConfigError("SourceConfig: 'generator' is only supported when transport is 'local'")
            generator = ctx.render(generator)
        generator_args = [ctx.render(a) for a in data.get("generator_args", [])]
        download_manifest = data.get("download_manifest", False)
        if not isinstance(download_manifest, bool):
            raise ConfigError(f"SourceConfig: download_manifest must be a bool, got {download_manifest!r}")
        key_filename = data.get("key_filename")
        if key_filename is not None:
            if transport != TransportKind.SFTP:
                raise ConfigError("SourceConfig: 'key_filename' only applies to 'sftp' transport")
            key_filename = str(ctx.resolve_local_path(Path(key_filename)))

        return cls(
            transport=transport,
            host=data.get("host"),
            port=port,
            username=data.get("username"),
            password=data.get("password"),
            key_filename=key_filename,
            files=files,
            directories=directories,
            generator=generator,
            generator_args=generator_args,
            download_manifest=download_manifest,
        )

    def to_dict(self) -> dict:
        return {
            "transport": self.transport.value,
            "host": self.host,
            "port": self.port,
            "username": self.username,
            "password": "****" if self.password else None,
            "key_filename": self.key_filename,
            "files": [f.to_dict() for f in self.files],
            "directories": [d.to_dict() for d in self.directories],
            "generator": self.generator,
            "generator_args": list(self.generator_args),
            "download_manifest": self.download_manifest,
        }


# ── Staging ───────────────────────────────────────────────────────────


@dataclass
class StagingConfig:
    directory: str
    resolved_path: Path
    transport: TransportKind = TransportKind.LOCAL

    @classmethod
    def from_dict(cls, data: dict, ctx: Context | None = None) -> StagingConfig:
        ctx = ctx or Context()
        transport = _parse_transport(data.get("transport", "local"))
        if transport != TransportKind.LOCAL:
            raise ConfigError("Staging must use 'local' transport")

        directory = _required(data, "directory", "StagingConfig")
        resolved_path = ctx.resolve_local_path(Path(directory))

        return cls(
            transport=transport,
            directory=directory,
            resolved_path=resolved_path,
        )

    def to_dict(self) -> dict:
        return {
            "transport": self.transport.value,
            "directory": self.directory,
            "resolved_path": str(self.resolved_path),
        }


# ── Destination ───────────────────────────────────────────────────────


@dataclass
class DestinationConfig:
    transport: TransportKind
    directory: str
    resolved_path: Path | PurePosixPath
    host: str | None = None
    port: int | None = None
    username: str | None = None
    password: str | None = None
    key_filename: str | None = None
    files: list[str] = field(default_factory=list)
    directories: list[str] = field(default_factory=list)
    upload_manifest: bool = False

    @classmethod
    def from_dict(cls, data: dict, ctx: Context | None = None) -> DestinationConfig:
        ctx = ctx or Context()
        transport = _parse_transport(_required(data, "transport", "DestinationConfig"))
        directory = _required(data, "directory", "DestinationConfig")
        if transport == TransportKind.LOCAL:
            resolved_path: Path | PurePosixPath = ctx.resolve_local_path(Path(directory))
        else:
            resolved_path = PurePosixPath(ctx.render(directory))

        files = [ctx.render(f) for f in data.get("files", [])]
        directories = [ctx.render(d) for d in data.get("directories", [])]
        upload_manifest = data.get("upload_manifest", False)
        if not isinstance(upload_manifest, bool):
            raise ConfigError(f"DestinationConfig: upload_manifest must be a bool, got {upload_manifest!r}")
        key_filename = data.get("key_filename")
        if key_filename is not None:
            if transport != TransportKind.SFTP:
                raise ConfigError("DestinationConfig: 'key_filename' only applies to 'sftp' transport")
            key_filename = str(ctx.resolve_local_path(Path(key_filename)))

        return cls(
            transport=transport,
            directory=directory,
            resolved_path=resolved_path,
            host=data.get("host"),
            port=data.get("port"),
            username=data.get("username"),
            password=data.get("password"),
            key_filename=key_filename,
            files=files,
            directories=directories,
            upload_manifest=upload_manifest,
        )

    def to_dict(self) -> dict:
        return {
            "transport": self.transport.value,
            "host": self.host,
            "port": self.port,
            "username": self.username,
            "password": "****" if self.password else None,
            "key_filename": self.key_filename,
            "directory": self.directory,
            "resolved_path": str(self.resolved_path),
            "files": list(self.files),
            "directories": list(self.directories),
            "upload_manifest": self.upload_manifest,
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
    def from_dict(cls, data: dict, ctx: Context | None = None) -> AppConfig:
        ctx = ctx or Context()

        return cls(
            job=_required(data, "job", "AppConfig"),
            ledger_db=_required(data, "ledger_db", "AppConfig"),
            staging=StagingConfig.from_dict(_required(data, "staging", "AppConfig"), ctx),
            source=SourceConfig.from_dict(_required(data, "source", "AppConfig"), ctx),
            destination=DestinationConfig.from_dict(_required(data, "destination", "AppConfig"), ctx),
        )

    def to_dict(self) -> dict:
        return {
            "job": self.job,
            "ledger_db": self.ledger_db,
            "staging": self.staging.to_dict(),
            "source": self.source.to_dict(),
            "destination": self.destination.to_dict(),
        }
