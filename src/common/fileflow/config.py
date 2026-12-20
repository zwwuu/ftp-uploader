"""Parser for the fileflow job config. Standard library only."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from .context import ConfigError, Context
from .manifest import validate_relative_path
from .transport import TransportKind


def _parse_transport(value) -> TransportKind:
    try:
        return TransportKind(value)
    except ValueError:
        expected = [m.value for m in TransportKind]
        raise ConfigError(f"Unknown transport {value!r}, expected one of {expected}") from None


def _required(data: dict, key: str, where: str):
    if key not in data:
        raise ConfigError(f"{where}: missing required key: {key!r}")
    return data[key]


def _parse_port(port, where: str) -> int | None:
    if port is None:
        return None
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise ConfigError(f"{where}: port must be an int in range 1-65535, got {port!r}")
    return port


def _resolve_path(raw: str, transport: TransportKind, ctx: Context) -> Path | PurePosixPath:
    if transport == TransportKind.LOCAL:
        return ctx.resolve_local_path(raw)
    return PurePosixPath(ctx.render(raw))


def _validate_transport_fields(
    *,
    transport: TransportKind,
    host: str | None,
    port: int | None,
    username: str | None,
    password: str | None,
    key_filename: str | None,
    host_key_policy: str,
    where: str,
) -> None:
    if transport == TransportKind.LOCAL:
        if any(v is not None for v in (host, port, username, password, key_filename)):
            raise ConfigError(f"{where}: local transport does not accept host/port/credentials")
        if host_key_policy != "reject":
            raise ConfigError(f"{where}: host_key_policy only applies to sftp transport")
        return

    if not isinstance(host, str) or not host.strip():
        raise ConfigError(f"{where}: {transport.value} transport requires a non-empty 'host'")

    if transport == TransportKind.FTP:
        if key_filename is not None or host_key_policy != "reject":
            raise ConfigError(f"{where}: key_filename/host_key_policy only apply to sftp transport")
        if password is not None and not username:
            raise ConfigError(f"{where}: ftp password requires a username")
        return

    if transport == TransportKind.SFTP:
        if not isinstance(username, str) or not username.strip():
            raise ConfigError(f"{where}: sftp transport requires 'username'")
        if not password and not key_filename:
            raise ConfigError(f"{where}: sftp transport requires 'password' or 'key_filename'")
        if host_key_policy not in ("reject", "auto_add"):
            raise ConfigError(
                f"{where}: host_key_policy must be 'reject' or 'auto_add', got {host_key_policy!r}"
            )


# ── File & Directory ──────────────────────────────────────────────────


@dataclass
class FileConfig:
    path: str
    resolved_path: Path | PurePosixPath
    optional: bool = False

    @classmethod
    def from_dict(cls, data: dict, transport: TransportKind, ctx: Context | None = None) -> FileConfig:
        ctx = ctx or Context()
        if "path" in data:
            path = data["path"]
        elif "directory" in data and "name" in data:
            directory = data["directory"].rstrip("/\\")
            name = data["name"].lstrip("/\\")
            path = f"{directory}/{name}" if directory else name
        else:
            raise ConfigError("FileConfig: missing required key: 'path' (or 'directory' + 'name')")
        if not isinstance(path, str) or not path.strip():
            raise ConfigError(f"FileConfig: path must be a non-empty string, got {path!r}")

        optional = data.get("optional", False)
        if not isinstance(optional, bool):
            raise ConfigError(f"FileConfig: optional must be a bool, got {optional!r}")

        return cls(
            path=path,
            resolved_path=_resolve_path(path, transport, ctx),
            optional=optional,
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
        if not isinstance(path, str) or not path.strip():
            raise ConfigError(f"DirectoryConfig: path must be a non-empty string, got {path!r}")

        optional = data.get("optional", False)
        if not isinstance(optional, bool):
            raise ConfigError(f"DirectoryConfig: optional must be a bool, got {optional!r}")

        return cls(
            path=path,
            resolved_path=_resolve_path(path, transport, ctx),
            optional=optional,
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
    host_key_policy: str = "reject"
    files: list[FileConfig] = field(default_factory=list)
    directories: list[DirectoryConfig] = field(default_factory=list)
    generator: str | None = None
    generator_args: list[str] = field(default_factory=list)
    generator_timeout_seconds: float | None = None

    @classmethod
    def from_dict(cls, data: dict, ctx: Context | None = None) -> SourceConfig:
        ctx = ctx or Context()
        transport = _parse_transport(_required(data, "transport", "SourceConfig"))
        host = data.get("host")
        port = _parse_port(data.get("port"), "SourceConfig")
        username = data.get("username")
        password = data.get("password")
        key_filename = data.get("key_filename")
        if key_filename is not None:
            key_filename = ctx.render(key_filename)
        host_key_policy = data.get("host_key_policy", "reject")

        _validate_transport_fields(
            transport=transport,
            host=host,
            port=port,
            username=username,
            password=password,
            key_filename=key_filename,
            host_key_policy=host_key_policy,
            where="SourceConfig",
        )

        raw_files = data.get("files", [])
        raw_dirs = data.get("directories", [])
        if not isinstance(raw_files, list) or not isinstance(raw_dirs, list):
            raise ConfigError("SourceConfig: 'files' and 'directories' must be lists")
        files = [FileConfig.from_dict(f, transport, ctx) for f in raw_files]
        directories = [DirectoryConfig.from_dict(d, transport, ctx) for d in raw_dirs]
        if not files and not directories:
            raise ConfigError("SourceConfig: at least one entry in 'files' or 'directories' is required")

        generator = data.get("generator")
        if generator is not None:
            generator = ctx.render(generator)
        raw_args = data.get("generator_args", [])
        if not isinstance(raw_args, list):
            raise ConfigError("SourceConfig: 'generator_args' must be a list")
        generator_args = [ctx.render(a) for a in raw_args]

        timeout = data.get("generator_timeout_seconds")
        if timeout is not None and (
            isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0
        ):
            raise ConfigError("SourceConfig: 'generator_timeout_seconds' must be a positive number")

        return cls(
            transport=transport,
            host=host,
            port=port,
            username=username,
            password=password,
            key_filename=key_filename,
            host_key_policy=host_key_policy,
            files=files,
            directories=directories,
            generator=generator,
            generator_args=generator_args,
            generator_timeout_seconds=timeout,
        )

    def to_dict(self) -> dict:
        return {
            "transport": self.transport.value,
            "host": self.host,
            "port": self.port,
            "username": self.username,
            "password": "****" if self.password else None,
            "key_filename": self.key_filename,
            "host_key_policy": self.host_key_policy,
            "files": [f.to_dict() for f in self.files],
            "directories": [d.to_dict() for d in self.directories],
            "generator": self.generator,
            "generator_args": list(self.generator_args),
            "generator_timeout_seconds": self.generator_timeout_seconds,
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
            raise ConfigError("StagingConfig: staging must use 'local' transport")

        directory = _required(data, "directory", "StagingConfig")
        if not isinstance(directory, str) or not directory.strip():
            raise ConfigError(f"StagingConfig: directory must be a non-empty string, got {directory!r}")

        return cls(
            transport=transport,
            directory=directory,
            resolved_path=ctx.resolve_local_path(directory),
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
    host_key_policy: str = "reject"
    files: list[str] = field(default_factory=list)
    directories: list[str] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: dict, ctx: Context | None = None) -> DestinationConfig:
        ctx = ctx or Context()
        transport = _parse_transport(_required(data, "transport", "DestinationConfig"))
        directory = _required(data, "directory", "DestinationConfig")
        if not isinstance(directory, str) or not directory.strip():
            raise ConfigError(f"DestinationConfig: directory must be a non-empty string, got {directory!r}")

        host = data.get("host")
        port = _parse_port(data.get("port"), "DestinationConfig")
        username = data.get("username")
        password = data.get("password")
        key_filename = data.get("key_filename")
        if key_filename is not None:
            key_filename = ctx.render(key_filename)
        host_key_policy = data.get("host_key_policy", "reject")

        _validate_transport_fields(
            transport=transport,
            host=host,
            port=port,
            username=username,
            password=password,
            key_filename=key_filename,
            host_key_policy=host_key_policy,
            where="DestinationConfig",
        )

        raw_files = data.get("files", [])
        raw_dirs = data.get("directories", [])
        if not isinstance(raw_files, list) or not isinstance(raw_dirs, list):
            raise ConfigError("DestinationConfig: 'files' and 'directories' must be lists")

        files = [validate_relative_path(ctx.render(f), "DestinationConfig.files") for f in raw_files]
        directories = [
            validate_relative_path(ctx.render(d), "DestinationConfig.directories") for d in raw_dirs
        ]

        return cls(
            transport=transport,
            directory=directory,
            resolved_path=_resolve_path(directory, transport, ctx),
            host=host,
            port=port,
            username=username,
            password=password,
            key_filename=key_filename,
            host_key_policy=host_key_policy,
            files=files,
            directories=directories,
        )

    def identity(self) -> dict:
        return {
            "transport": self.transport.value,
            "host": self.host,
            "port": self.port,
            "username": self.username,
            "directory": str(self.resolved_path),
        }

    def to_dict(self) -> dict:
        return {
            "transport": self.transport.value,
            "host": self.host,
            "port": self.port,
            "username": self.username,
            "password": "****" if self.password else None,
            "key_filename": self.key_filename,
            "host_key_policy": self.host_key_policy,
            "directory": self.directory,
            "resolved_path": str(self.resolved_path),
            "files": list(self.files),
            "directories": list(self.directories),
        }


# ── Top-level ─────────────────────────────────────────────────────────


@dataclass
class AppConfig:
    job: str
    ledger_db: str | None
    staging: StagingConfig
    source: SourceConfig
    destination: DestinationConfig

    @classmethod
    def from_dict(cls, data: dict, ctx: Context | None = None) -> AppConfig:
        ctx = ctx or Context()
        job = _required(data, "job", "AppConfig")
        if not isinstance(job, str) or not job.strip():
            raise ConfigError(f"AppConfig: job must be a non-empty string, got {job!r}")

        ledger_db = _required(data, "ledger_db", "AppConfig")
        if ledger_db is not None and (not isinstance(ledger_db, str) or not ledger_db.strip()):
            raise ConfigError(f"AppConfig: ledger_db must be a non-empty string or null, got {ledger_db!r}")

        return cls(
            job=job,
            ledger_db=ledger_db,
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
