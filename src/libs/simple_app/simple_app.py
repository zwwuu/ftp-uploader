import argparse
import json
from abc import ABC, abstractmethod
from pathlib import Path

from libs.logging import log, setup_logging
from libs.utils import exe_dir


def _resolve_config_path(raw_path: str | Path) -> Path:
    path = Path(raw_path)
    if not path.is_absolute():
        path = Path(exe_dir()) / path
    return path.resolve()


class SimpleApp(ABC):
    # -- identity: declared by each app's subclass (required) --
    APP_NAME = None
    VERSION = None
    CONFIG_PATH = None
    CONFIGS = {}
    
    # -- components: filled by the framework --
    LOGGER = None

    def __init__(self, argv=None):
        """
        argv: CLI args (None = sys.argv).
        """
        if not self.APP_NAME:
            raise TypeError(f"{type(self).__name__} must set APP_NAME")

        if not self.VERSION:
            raise TypeError(f"{type(self).__name__} must set VERSION")

        parser = argparse.ArgumentParser(prog=self.APP_NAME)
        parser.add_argument("--version", action="version", version=f"{self.APP_NAME}v{self.VERSION}")
        self.extra_args(parser)
        self.args: argparse.Namespace = parser.parse_args(argv)

        setup_logging()
        self.LOGGER = log

        self.CONFIGS = dict(self.CONFIGS)
        if self.CONFIG_PATH is not None:
            if isinstance(self.CONFIG_PATH, dict):
                for name, path in self.CONFIG_PATH.items():
                    with open(_resolve_config_path(path), "r", encoding="utf-8") as f:
                        self.CONFIGS[name] = json.load(f)
            else:
                with open(_resolve_config_path(self.CONFIG_PATH), "r", encoding="utf-8") as f:
                    self.CONFIGS["app"] = json.load(f)

        
    # -- customization points: override in the subclass --
    def extra_args(self, parser):
        """Add app-specific CLI flags. Default: none."""

    # -- lifecycle: the framework calls these in order --
    def setup(self):
        """Optional hook: runs after bootstrap, before run()."""

    @abstractmethod
    def run(self):
        """The app's logic. Subclasses must implement this."""

    def teardown(self):
        """Optional hook: always runs after run(), even on error."""

    @classmethod
    def main(cls, argv=None):
        """Entry point: bootstrap, then setup() -> run() -> teardown().

        Returns the exit code: run()'s return value, 0 when run() returns None, 130 on Ctrl-C, 1 on unhandled error
        """
        app = cls(argv=argv)
        try:
            app.setup()
            exit_code = app.run()
            return 0 if exit_code is None else exit_code
        except KeyboardInterrupt:
            app.LOGGER.warning("interrupted by user")
            return 130
        except Exception:
            app.LOGGER.exception("unhandled error")
            return 1
        finally:
            try:
                app.teardown()
            except Exception:
                app.LOGGER.exception("teardown failed")
