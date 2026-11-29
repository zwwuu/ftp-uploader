from pathlib import Path


class Context:
    """App context: fills {placeholders}"""

    def __init__(self,  **values: str):
        # placeholder values come only from the app, e.g. Context(year="2026", category="sales")
        self.values = dict(values)
        # relative local paths are resolved against the program's directory

    def render(self, template: str|Path) -> str:
        try:
            if isinstance(template, Path):
                template = str(template)
            return template.format_map(self.values)
        except KeyError as e:
            raise RuntimeError(f"Unknown placeholder {e} in {template!r}") from None
