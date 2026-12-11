"""Centralized logging configuration, secret redaction, and request/submission context."""
from __future__ import annotations

import contextvars
import logging
from logging.handlers import RotatingFileHandler
import os
import re

request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar('request_id', default='-')
submission_id_var: contextvars.ContextVar[str] = contextvars.ContextVar('submission_id', default='-')

_REDACT_PATTERNS = (
    (re.compile(r'(?i)(["\']?(?:password|passwd|secret_key|session_token|csrf_token|api_key|token)["\']?\s*[=:]\s*)(["\'])([^"\'\r\n]*)\2'), r'\1\2[REDACTED]\2'),
    (re.compile(r'(?i)(password|passwd|secret_key|session_token|csrf_token|api_key|token)(\s*[=:]\s*)([^\s,;&"\']+)'), r'\1\2[REDACTED]'),
    (re.compile(r'(?i)(authorization\s*:\s*bearer\s+)([^\s,;&"\']+)'), r'\1[REDACTED]'),
    (re.compile(r'(?i)(cookie\s*:\s*)([^\r\n]+)'), r'\1[REDACTED]'),
)

_SAFE_REQUEST_ID_RE = re.compile(r'^[A-Za-z0-9._-]{1,64}$')


def sanitize_request_id(value: str | None) -> str | None:
    if not value:
        return None
    text = str(value).strip()
    return text if _SAFE_REQUEST_ID_RE.match(text) else None


def redact_sensitive_text(text: str) -> str:
    result = text
    for pattern, repl in _REDACT_PATTERNS:
        result = pattern.sub(repl, result)
    return result


class ContextFilter(logging.Filter):
    """Injects request_id and submission_id from contextvars into log records."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = request_id_var.get('-')
        record.submission_id = submission_id_var.get('-')
        return True


class RedactingFilter(logging.Filter):
    """Masks sensitive credentials/tokens in formatted log messages."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
        except Exception:
            rendered = str(record.msg)
        redacted = redact_sensitive_text(rendered)
        if redacted != rendered:
            record.msg = redacted
            record.args = ()
        return True


class RedactingFormatter(logging.Formatter):
    """Formats log records and redacts sensitive values including exception tracebacks."""

    def format(self, record: logging.LogRecord) -> str:
        return redact_sensitive_text(super().format(record))


_UNSET = object()


def configure_logging(app=None, log_dir: str | None | object = _UNSET, level: str | int = 'INFO') -> logging.Logger:
    """Idempotently configure root logging with redaction and optional rotating file output."""
    root = logging.getLogger()
    fmt = RedactingFormatter(
        '%(asctime)s %(levelname)s [req=%(request_id)s sub=%(submission_id)s] %(name)s: %(message)s'
    )
    ctx_filter = ContextFilter()
    redact_filter = RedactingFilter()

    if not getattr(root, '_easyoj_logging_configured', False):
        resolved_level = getattr(logging, str(level).upper(), logging.INFO) if isinstance(level, str) else int(level)
        root.setLevel(resolved_level)
        if not root.handlers:
            stream_handler = logging.StreamHandler()
            stream_handler.setFormatter(fmt)
            stream_handler.addFilter(ctx_filter)
            stream_handler.addFilter(redact_filter)
            root.addHandler(stream_handler)
        else:
            for handler in root.handlers:
                handler.addFilter(ctx_filter)
                handler.addFilter(redact_filter)
                if not isinstance(handler.formatter, RedactingFormatter):
                    base_fmt = getattr(handler.formatter, '_fmt', None)
                    date_fmt = getattr(handler.formatter, 'datefmt', None)
                    handler.setFormatter(RedactingFormatter(base_fmt, datefmt=date_fmt) if base_fmt else fmt)
        root._easyoj_logging_configured = True

    target_dir = (app.config.get('LOG_DIR') if app is not None else None) if log_dir is _UNSET else log_dir
    if target_dir and not getattr(root, '_easyoj_file_handler_configured', False):
        try:
            os.makedirs(target_dir, exist_ok=True)
            max_bytes = int((app.config.get('LOG_MAX_BYTES') if app is not None else None) or 10 * 1024 * 1024)
            backup_count = int((app.config.get('LOG_BACKUP_COUNT') if app is not None else None) or 5)
            file_handler = RotatingFileHandler(
                os.path.join(target_dir, 'easyoj.log'),
                maxBytes=max(1024, max_bytes),
                backupCount=max(1, backup_count),
                encoding='utf-8',
            )
            file_handler.setFormatter(fmt)
            file_handler.addFilter(ctx_filter)
            file_handler.addFilter(redact_filter)
            root.addHandler(file_handler)
            root._easyoj_file_handler_configured = True
        except OSError:
            pass

    return root
