from collections import deque
from datetime import datetime, timezone
import logging

from app.core.ai_analyzer import redact_sensitive_data


class RingBufferLogHandler(logging.Handler):
    def __init__(self, maxlen: int = 200) -> None:
        super().__init__()
        self._buffer: deque[dict[str, str]] = deque(maxlen=maxlen)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record) if self.formatter else record.getMessage()
            entry = {
                "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
                "level": record.levelname,
                "logger": record.name,
                "message": redact_sensitive_data(msg),
            }
            self._buffer.append(entry)
        except Exception:
            pass

    def get_entries(self, level: str = "ALL") -> list[dict[str, str]]:
        lvl = level.upper()
        entries = list(reversed(self._buffer))
        if lvl == "ERROR":
            return [e for e in entries if e["level"] in ("ERROR", "CRITICAL")]
        if lvl == "WARNING":
            return [e for e in entries if e["level"] in ("WARNING", "ERROR", "CRITICAL")]
        return entries


ring_log_handler = RingBufferLogHandler(maxlen=200)
