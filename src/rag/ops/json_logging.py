"""
One-JSON-object-per-line logging for Cloud Run Jobs.

Cloud Logging parses a JSON line on stdout into jsonPayload and maps `severity`
onto the entry's level, so fields passed through `extra=` become queryable
(e.g. jsonPayload.episodes_added > 0 in a log-based alert).
"""

import json
import logging
import sys

# Attributes every LogRecord carries; anything else on a record came from extra=.
_STANDARD_RECORD_ATTRS = frozenset(vars(logging.LogRecord("", 0, "", 0, "", None, None))) | {"message", "asctime", "taskName"}
_PAYLOAD_SEVERITY = "severity"
_PAYLOAD_MESSAGE = "message"
_PAYLOAD_LOGGER = "logger"
_PAYLOAD_EXCEPTION = "exception"


class CloudLoggingJsonFormatter(logging.Formatter):
    """Render a record as one JSON object: severity, message, logger, plus extra fields."""

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            _PAYLOAD_SEVERITY: record.levelname,
            _PAYLOAD_MESSAGE: record.getMessage(),
            _PAYLOAD_LOGGER: record.name,
        }
        payload.update({key: value for key, value in vars(record).items() if key not in _STANDARD_RECORD_ATTRS})
        if record.exc_info:
            payload[_PAYLOAD_EXCEPTION] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str, ensure_ascii=False)


def configure_json_logging(level: int = logging.INFO) -> None:
    """Send all logging to stdout as JSON lines, replacing any handlers already set."""
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(CloudLoggingJsonFormatter())
    logging.basicConfig(level=level, handlers=[handler], force=True)
