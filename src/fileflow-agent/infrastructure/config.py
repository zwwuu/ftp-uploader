"""Infrastructure -- config parser: JSON dict -> typed config.

One builder reads the dataclasses themselves: ``_build`` turns a
dict into a dataclass from its fields and type hints, so the shape
of the config is defined once, in the dataclasses. Anything wrong
raises ``ConfigError`` naming the FIRST problem found (missing keys,
wrong types, unknown keys, unknown source/transport kinds, unknown
template tokens, out-of-range values) instead of failing halfway
through a run, after files were already downloaded, with a bare
KeyError. ``load_config`` reads a file and parses it; ``--action validate``
checks the manifest contract in staging and exits.

The parser checks shape only. It does not check that a named env
var is set -- the env may be set on the deployment machine, not
the machine running the check -- and it does not connect to
anything. Secrets still resolve at build time, env-first with a
literal fallback, as before.

One config is one job. Templates render against the job's own
``variables`` and nothing else -- there are no built-in tokens --
so a typo fails at startup but a future app's own tokens are
never 'unknown'.
"""

from __future__ import annotations

import json
from dataclasses import MISSING, dataclass, field, fields, is_dataclass
from pathlib import Path
from types import UnionType
from typing import ClassVar, Union, get_args, get_origin, get_type_hints

from ..domain.integrity import render_name, render_template
from ..domain.procedures import get_procedure
from .playwright_source import PlaywrightSourceError
from .playwright_source import validate_actions as validate_playwright_actions
from .selenium_source import SeleniumSourceError, validate_actions

# JSON key -> dataclass field, where they differ ("transport" is the
# kind selector; "from" is a Python keyword).
_FIELD_KEY = {"kind": "transport", "from_addr": "from"}
# Keys a transport carries, inline in a destination / remote source.
_TRANSPORT_KEYS = {
    "transport",
    "host",
    "port",
    "username",
    "password_env",
    "password",
    "key_file_env",
    "key_file",
    "root",
}
# Field -> (min, max); None means unbounded.
_RANGES = {
    "port": (1, 65535),
    "smtp_port": (1, 65535),
    "timeout_seconds": (1, None),
    "min_age_seconds": (0, None),
}
# Tokens the renderer supplies per file, which always win at
# render time. A job variable by one of these names could never
# render, so it is a config error -- a silent trap otherwise.
PER_RENDER_TOKENS = {"name", "ext", "run_id"}


class ConfigError(ValueError):
    """The config file is invalid; str() names the first problem found."""


# -- typed config -------------------------------------------------------


@dataclass(frozen=True)
class TransportConfig:
    """One transport, wherever it appears: destination or remote source."""

    kind: str = "local"
    host: str = ""
    port: int = 21
    username: str = ""
    password_env: str | None = None
    password: str | None = None
    key_file_env: str | None = None
    key_file: str | None = None
    root: str = ""


@dataclass(frozen=True)
class RemoteFile:
    directory: str
    name: str
    optional: bool = False


@dataclass(frozen=True)
class WebsiteSourceConfig:
    type: ClassVar[str] = "website"
    url: str = ""
    timeout_seconds: int = 60


@dataclass(frozen=True)
class LocalSourceConfig:
    type: ClassVar[str] = "local"
    path: str = ""


@dataclass(frozen=True)
class LocalDirSourceConfig:
    type: ClassVar[str] = "local-dir"
    directory: str = ""
    pattern: str = "*"
    min_age_seconds: float = 2


@dataclass(frozen=True)
class RemoteDirSourceConfig:
    type: ClassVar[str] = "remote-dir"
    transport: TransportConfig = TransportConfig()
    remote_dir: str = ""
    pattern: str = "*"
    min_age_seconds: float = 5


@dataclass(frozen=True)
class RemoteFilesSourceConfig:
    type: ClassVar[str] = "remote-files"
    transport: TransportConfig = TransportConfig()
    files: tuple[RemoteFile, ...] = ()
    min_age_seconds: float = 5


@dataclass(frozen=True)
class SmbSourceConfig:
    type: ClassVar[str] = "smb"
    server: str = ""
    share: str = ""
    path: str = ""
    pattern: str = "*"
    min_age_seconds: float = 5
    username: str = ""
    password_env: str | None = None


@dataclass(frozen=True)
class SeleniumSourceConfig:
    type: ClassVar[str] = "selenium"
    actions: tuple[dict, ...] = ()
    headless: bool = True
    timeout_seconds: int = 60
    executable_path: str | None = None


@dataclass(frozen=True)
class PlaywrightSourceConfig:
    type: ClassVar[str] = "playwright"
    actions: tuple[dict, ...] = ()
    headless: bool = True
    timeout_seconds: int = 60
    executable_path: str | None = None


SourceConfig = (
    WebsiteSourceConfig
    | LocalSourceConfig
    | LocalDirSourceConfig
    | RemoteDirSourceConfig
    | RemoteFilesSourceConfig
    | SmbSourceConfig
    | SeleniumSourceConfig
    | PlaywrightSourceConfig
)
"""Parser for the fileflow job config. Standard library only."""
import json
import os
import posixpath
import sys
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

TRANSPORTS = {"local", "ftp", "sftp"}


class ConfigError(Exception):
    pass


class Context:
    """App context: fills {placeholders} and anchors relative local paths."""

    def __init__(self, base_dir: Optional[str] = None, **values: str):
        # placeholder values come only from the app, e.g. Context(year="2026", category="sales")
        self.values = dict(values)
        # relative local paths are resolved against the program's directory
        self.base_dir = os.path.abspath(base_dir or os.path.dirname(os.path.abspath(sys.argv[0])))

    def render(self, template: str) -> str:
        try:
            return template.format_map(self.values)
        except KeyError as e:
            raise ConfigError(f"Unknown placeholder {e} in {template!r}") from None

    def local_path(self, template: str) -> str:
        """Fill placeholders, then return an absolute, cleaned local path."""
        return os.path.normpath(os.path.join(self.base_dir, self.render(template)))

    def path_for(self, transport: str, template: str) -> str:
        """Local: resolve to absolute. ftp/sftp: fill placeholders only."""
        if transport == "local":
            return self.local_path(template)
        return self.render(template)


def _require(data: dict, key: str, where: str):
    if key not in data:
        raise ConfigError(f"Missing '{key}' in {where}")
    return data[key]


def _transport(data: dict, where: str) -> str:
    transport = _require(data, "transport", where)
    if transport not in TRANSPORTS:
        raise ConfigError(f"{where}: unsupported transport {transport!r}")
    return transport


def _connection(data: dict, transport: str, where: str) -> Tuple[Optional[str], Optional[int], Optional[str]]:
    """host/port/username: required for ftp/sftp, ignored for local."""
    if transport == "local":
        return None, None, None
    return (
        _require(data, "host", where),
        int(_require(data, "port", where)),
        _require(data, "username", where),
    )


@dataclass
class SourceFile:
    directory: str
    name: str
    path: str  # directory + name
    optional: bool = False

    @classmethod
    def from_dict(cls, data: dict, transport: str, ctx: Context, where: str) -> "SourceFile":
        directory = ctx.path_for(transport, _require(data, "directory", where))
        name = ctx.render(_require(data, "name", where))
        join = os.path.join if transport == "local" else posixpath.join
        return cls(directory, name, join(directory, name), bool(data.get("optional", False)))


@dataclass
class Source:
    transport: str
    host: Optional[str] = None
    port: Optional[int] = None
    username: Optional[str] = None
    password_env: Optional[str] = None
    files: List[SourceFile] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: dict, ctx: Context, where: str = "source") -> "Source":
        transport = _transport(data, where)
        host, port, username = _connection(data, transport, where)
        return cls(
            transport=transport,
            host=host,
            port=port,
            username=username,
            password_env=data.get("password_env"),
            files=[
                SourceFile.from_dict(f, transport, ctx, f"{where}.files[{i}]")
                for i, f in enumerate(_require(data, "files", where))
            ],
        )

    def password(self) -> Optional[str]:
        """Read the password from the environment only when needed."""
        if not self.password_env:
            return None
        value = os.environ.get(self.password_env)
        if value is None:
            raise ConfigError(f"Environment variable {self.password_env} is not set")
        return value


@dataclass
class Destination:
    transport: str
    path: str
    host: Optional[str] = None
    port: Optional[int] = None
    username: Optional[str] = None

    @classmethod
    def from_dict(cls, data: dict, ctx: Context, where: str = "destination") -> "Destination":
        transport = _transport(data, where)
        host, port, username = _connection(data, transport, where)
        return cls(
            transport=transport,
            path=ctx.path_for(transport, _require(data, "path", where)),
            host=host,
            port=port,
            username=username,
        )


@dataclass
class JobConfig:
    job: str
    category: str
    ledger_db: str    # absolute, local
    staging_dir: str  # absolute, local
    source: Source
    destination: Destination

    @classmethod
    def from_dict(cls, data: dict, ctx: Optional[Context] = None) -> "JobConfig":
        ctx = ctx or Context()
        return cls(
            job=_require(data, "job", "config"),
            category=_require(data, "category", "config"),
            ledger_db=ctx.local_path(_require(data, "ledger_db", "config")),
            staging_dir=ctx.local_path(_require(data, "staging_dir", "config")),
            source=Source.from_dict(_require(data, "source", "config"), ctx),
            destination=Destination.from_dict(_require(data, "destination", "config"), ctx),
        )

    @classmethod
    def load(cls, path: str, ctx: Optional[Context] = None) -> "JobConfig":
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, json.JSONDecodeError) as e:
            raise ConfigError(f"Cannot read {path}: {e}") from None
        return cls.from_dict(data, ctx)
