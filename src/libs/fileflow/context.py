from pathlib import Path

from libs.utils import exe_dir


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
            raise RuntimeError(f"Unknown placeholder {e} in {template}")
        except ValueError as e:
            raise RuntimeError(f"Bad placeholder syntax in {template}: {e}")

    def resolve_local_path(self, path: Path) -> Path:
        rendered = Path(self.render(path))
        if not rendered.is_absolute():
            rendered = Path(exe_dir()) / rendered
        return rendered.resolve()

    def to_dict(self) -> dict:
        return dict(self.values)
