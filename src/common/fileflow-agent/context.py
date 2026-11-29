from pathlib import Path

from common.utils import exe_dir


class Context:
    """App context: fills {placeholders} and resolves local paths."""

    def __init__(self, **values: str):
        self.values = dict(values)

    def render(self, template: str | Path) -> str:
        """Replace {placeholders} in a string or Path."""
        try:
            if isinstance(template, Path):
                template = str(template)
            return template.format_map(self.values)
        except KeyError as e:
            raise RuntimeError(f"Unknown placeholder {e} in {template!r}") from None

    def resolve_local_path(self, path: Path) -> Path:
        """Anchor a relative path to exe_dir(), then render placeholders."""
        if not path.is_absolute():
            path = Path(exe_dir()) / path
        return Path(self.render(path)).resolve()
