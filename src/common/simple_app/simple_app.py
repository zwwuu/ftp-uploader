import argparse

from common.logging import log, setup_logging


class SimpleApp:
    # -- identity: declared by each app's subclass (required) --
    APP_NAME = None
    VERSION = None

    # -- components: filled by the framework --
    LOGGER = None

    # -- components: filled by the app itself --
    MAILER = None

    def __init__(self, anchor, argv=None):
        """
        Args:
            anchor: __file__ of the app's entry module — the directory
                data files live next to from source.
            argv: CLI args (None = sys.argv).
        """
        if not self.APP_NAME:
            raise TypeError(
                f"{type(self).__name__} must set APP_NAME"
            )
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

    def run(self):
        """The app's logic. self.args/self.CONFIG/self.LOGGER/self.ROUTER
        are ready. Subclasses must implement this."""
        raise NotImplementedError(f"{type(self).__name__} must implement run()")

    def teardown(self):
        """Optional hook: always runs after run(), even on error."""

    @classmethod
    def main(cls, anchor, argv=None):
        """Entry point: bootstrap, then setup() -> run() -> teardown().

        Returns the exit code: run()'s return value
        """
        app = cls(anchor=anchor, argv=argv)
        try:
            app.setup()
            return app.run()
        except KeyboardInterrupt:
            app.LOGGER.warning("interrupted by user")
            return
        except Exception:
            app.LOGGER.exception("unhandled error")
            return
        finally:
            try:
                app.teardown()
            except Exception:
                app.LOGGER.exception("teardown failed")
