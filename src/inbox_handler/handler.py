from libs.fileflow.agent_app import AgentApp
from libs.fileflow.context import Context

from .meta import APP_NAME, VERSION


class InboxHandler(AgentApp):
    APP_NAME = APP_NAME
    VERSION = VERSION
    CONFIG_PATH = "./agent.json"

    def extra_args(self, parser):
        parser.add_argument("--client", default=None, help="client name for {client} placeholders")

    def init_context(self) -> Context:
        return Context("ftp")
