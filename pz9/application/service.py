import logging, os
from application.common import Runtime

logging.basicConfig(level=logging.INFO)
kind = os.environ["SERVICE_KIND"]
if kind not in ("users", "duty", "incidents", "escalation"):
    raise RuntimeError("Unknown service kind")
module = __import__("application." + kind, fromlist=["build"])
app = module.build(Runtime(kind))
