"""Structured JSON logging to stdout + rotating file (data/logs/app.log)."""

import json
import logging
import logging.handlers
import os
import contextvars

run_id_var = contextvars.ContextVar("run_id", default="-")

LOG_DIR = os.path.join(os.environ.get("LEADGEN_DATA_DIR") or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data"), "logs")


class JsonFormatter(logging.Formatter):
    def format(self, record):
        payload = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S"),
            "level": record.levelname,
            "logger": record.name,
            "run_id": run_id_var.get(),
            "msg": record.getMessage(),
        }
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload)


def setup_logging():
    root = logging.getLogger()
    if getattr(root, "_leadgen_configured", False):
        return
    os.makedirs(LOG_DIR, exist_ok=True)
    root.setLevel(os.environ.get("LOG_LEVEL", "INFO"))
    fmt = JsonFormatter()
    for handler in (
        logging.StreamHandler(),
        logging.handlers.RotatingFileHandler(
            os.path.join(LOG_DIR, "app.log"), maxBytes=5_000_000, backupCount=5),
    ):
        handler.setFormatter(fmt)
        root.addHandler(handler)
    root._leadgen_configured = True
