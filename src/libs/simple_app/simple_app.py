import argparse
from abc import ABC, abstractmethod

from common.logging import log, setup_logging


class SimpleApp(ABC):
    # -- identity: declared by each app's subclass (required) --
    APP_NAME = None
    VERSION = None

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
