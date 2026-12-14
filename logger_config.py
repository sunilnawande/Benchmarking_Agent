"""Centralized rotating file logging for BenchmarkAgent modules."""
from __future__ import annotations

import logging
import os
import re
import uuid
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
LOG_DIR = BASE_DIR / "logs"
LOG_FILE = LOG_DIR / "agent.log"
IST = timezone(timedelta(hours=5, minutes=30), "IST")
ROOT_LOGGER_NAME = "benchmark_agent"

_SECRET_ENV_VARS = ("COMPANY_AI_API_KEY", "QWEN_API_KEY", "GROQ_API_KEY", "OPENAI_API_KEY")
_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]+", re.IGNORECASE)
_AUTH_KV_RE = re.compile(r"((?:api_key|authorization|token)\s*[:=]\s*['\"]?)([^'\"\s,}]+)", re.IGNORECASE)

_SESSION_ID = "--------"


def redact_secrets(text: str) -> str:
    """Mask API keys, Bearer tokens, and auth header values before writing logs."""
    if not text:
        return ""
    masked = _BEARER_RE.sub(r"\1[REDACTED]", str(text))
    masked = _AUTH_KV_RE.sub(r"\1[REDACTED]", masked)
    for env_name in _SECRET_ENV_VARS:
        val = os.getenv(env_name)
        if val and len(val) >= 6:
            masked = masked.replace(val, f"[REDACTED:{env_name}]")
    return masked


class _SessionContextFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.session_id = _SESSION_ID
        return True


class _SecretRedactionFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = redact_secrets(record.getMessage())
        record.args = ()
        if record.exc_text:
            record.exc_text = redact_secrets(record.exc_text)
        return True


class _ISTFormatter(logging.Formatter):
    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:
        dt = datetime.fromtimestamp(record.created, tz=IST)
        if datefmt:
            return dt.strftime(datefmt)
        return dt.strftime("%Y-%m-%d %H:%M:%S") + f",{int(record.msecs):03d} IST"


def _resolve_log_level(level: str | int | None = None) -> int:
    raw = level if level is not None else os.getenv("BENCHMARK_LOG_LEVEL", "DEBUG")
    if isinstance(raw, int):
        return raw
    return getattr(logging, str(raw).strip().upper(), logging.DEBUG)


def configure_logging(session_id: str | None = None, level: str | int | None = None) -> Path:
    """Configure the rotating file logger on the benchmark_agent namespace."""
    global _SESSION_ID
    if session_id:
        _SESSION_ID = session_id
    elif _SESSION_ID == "--------":
        _SESSION_ID = uuid.uuid4().hex[:8]

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    root_logger = logging.getLogger(ROOT_LOGGER_NAME)
    root_logger.setLevel(_resolve_log_level(level))
    root_logger.propagate = False

    for handler in root_logger.handlers:
        if isinstance(handler, RotatingFileHandler) and Path(handler.baseFilename) == LOG_FILE:
            return LOG_FILE

    handler = RotatingFileHandler(
        LOG_FILE,
        maxBytes=5 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    handler.setLevel(_resolve_log_level(level))
    handler.setFormatter(
        _ISTFormatter(
            "%(asctime)s | %(levelname)-7s | sid=%(session_id)s | %(module)s.%(funcName)s:%(lineno)d | %(message)s"
        )
    )
    handler.addFilter(_SessionContextFilter())
    handler.addFilter(_SecretRedactionFilter())
    root_logger.addHandler(handler)
    return LOG_FILE


def start_new_session() -> tuple[str, Path]:
    """Rotate to a fresh session ID for a new interactive or CLI agent invocation."""
    sid = uuid.uuid4().hex[:8]
    log_path = configure_logging(session_id=sid)
    return sid, log_path


def get_logger(module_name: str) -> logging.Logger:
    """Return a child logger under benchmark_agent, initializing file logging if needed."""
    root_logger = logging.getLogger(ROOT_LOGGER_NAME)
    if not root_logger.handlers:
        configure_logging()
    short_name = module_name.rsplit(".", 1)[-1]
    if short_name == "__main__":
        short_name = "main"
    return logging.getLogger(f"{ROOT_LOGGER_NAME}.{short_name}")
