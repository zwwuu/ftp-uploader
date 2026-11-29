import json
from pathlib import Path
from common.simple_app import SimpleApp
from common.utils import exe_dir
from common.sysinfo import all_info

from .meta import APP_NAME, VERSION

DEFAULT_CONFIG = {
    "subject": "Daily report",
    "recipients": ["ops@example.com"],
    "greeting": "Hello",
}

FALLBACK_TEMPLATE = "$greeting,\n\n$app report for $date.\n"


class InboxHandler(SimpleApp):
    APP_NAME = APP_NAME
    VERSION = VERSION

    def extra_args(self, parser):
        parser.add_argument("--config-dir", default=None, help="directory holding config.json (override)")

    def setup(self):
        config_file = Path(exe_dir()) / "agent.json"
        with open(config_file, 'r') as config:
            self.CONFIG = json.load(config)
       
    def run(self):       
        self.LOGGER.info(all_info())
        self.LOGGER.info("done")
        return 0
