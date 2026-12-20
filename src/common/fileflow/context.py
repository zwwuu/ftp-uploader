"""Template context for the flat FileFlow package.

Placeholders are deliberately small: ``{name}`` where ``name`` is a
plain Python identifier, plus ``{{`` and ``}}`` for literal braces.
Attribute access, indexing, conversions, and format specs are config
errors rather than template features.
"""

from __future__ import annotations

import re
from pathlib import Path


class ConfigError(ValueError):
    """A configuration value or template is invalid."""


_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")


def exe_dir() -> Path:
    """Return the mono-repo executable directory, or cwd standalone.

    In the mono repo this package lives at ``src/libs/fileflow`` and
    ``libs.utils.exe_dir`` is the authority. Standalone tests and
    library use should not need the mono repo merely to import or use
    ``Context``; relative paths then anchor to the current directory.
    """

    try:
        from common.utils import exe_dir as mono_exe_dir
    except ModuleNotFoundError as e:
        if e.name is not None and (e.name == "common" or e.name.startswith("common.")):
            return Path.cwd()
        raise
    return Path(mono_exe_dir())


class Context:
    """App context: fills {placeholders} and resolves local paths."""

    def __init__(self, **values: str):
        for key, value in values.items():
            if not isinstance(key, str) or _IDENTIFIER.fullmatch(key) is None:
                raise ConfigError(f"Context key must be an identifier, got {key!r}")
            if not isinstance(value, str):
                raise ConfigError(f"Context value {key!r} must be a string, got {value!r}")
        self.values = dict(values)

    def render(self, template: str | Path) -> str:
        """Replace plain ``{name}`` placeholders in a string or Path.

        Rendering is single-pass: braces inside a substituted value
        are data, not another template.
        """

        if isinstance(template, Path):
            template = str(template)
        if not isinstance(template, str):
            raise ConfigError(f"Template must be a string, got {template!r}")

        out: list[str] = []
        i = 0
        while i < len(template):
            char = template[i]
            if char == "{":
                if template.startswith("{{", i):
                    out.append("{")
                    i += 2
                    continue
                end = template.find("}", i + 1)
                if end < 0:
                    raise ConfigError(f"Bad placeholder syntax in {template!r}: missing '}}'")
                name = template[i + 1 : end]
                if _IDENTIFIER.fullmatch(name) is None:
                    raise ConfigError(
                        f"Bad placeholder {{{name}}} in {template!r}: "
                        "only plain {identifier} placeholders are supported"
                    )
                if name not in self.values:
                    raise ConfigError(f"Unknown placeholder {{{name}}} in {template!r}")
                out.append(self.values[name])
                i = end + 1
                continue
            if char == "}":
                if template.startswith("}}", i):
                    out.append("}")
                    i += 2
                    continue
                raise ConfigError(f"Bad placeholder syntax in {template!r}: single '}}'")
            out.append(char)
            i += 1
        return "".join(out)

    def resolve_rendered_local_path(self, rendered: str | Path) -> Path:
        """Resolve an already-rendered local path without rendering again."""

        path = Path(rendered)
        if not path.is_absolute():
            path = exe_dir() / path
        return path.resolve()

    def resolve_local_path(self, path: str | Path) -> Path:
        """Render ``path`` once, then resolve it against ``exe_dir``."""

        return self.resolve_rendered_local_path(self.render(path))

    def to_dict(self) -> dict[str, str]:
        return dict(self.values)
