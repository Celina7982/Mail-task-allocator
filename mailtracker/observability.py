"""Bounded, privacy-safe logging and in-process worker readiness."""
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import os
import sys
import threading
import time

from .config import ConfigurationError, ROOT


EVENTS = {
    "application_starting", "application_started", "application_stopping", "application_stopped",
    "application_failed", "worker_started", "worker_stopped", "worker_terminated", "poll_started",
    "poll_completed", "poll_failed", "message_failed", "presence_failed", "presence_completed",
    "source_read_failed", "staff_reloaded", "health_degraded", "health_recovered", "logging_failed",
}
COMPONENTS = {"mailtracker", "mailtracker.web", "mailtracker.pipeline", "mailtracker.sources",
              "mailtracker.presence", "mailtracker.classifier", "waitress", "flask_wtf.csrf"}
ERROR_TYPES = {"RuntimeError", "ValueError", "TypeError", "KeyError", "ImportError", "ModuleNotFoundError",
               "OSError", "PermissionError", "FileNotFoundError", "OperationalError", "IntegrityError",
               "ProgrammingError", "HTTPError", "HTTPStatusError", "ReadTimeout", "ConnectTimeout",
               "ConnectError", "TimeoutError", "KeyboardInterrupt", "SystemExit", "AssertionError"}


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def monitoring_digest(cfg, *, required=False):
    """Validate credentials; production requires one, development can deny all access."""
    options = cfg.get("health", {})
    if not isinstance(options, dict):
        raise ConfigurationError("health must be a configuration mapping")
    name = options.get("token_env", "TRACKER_HEALTH_TOKEN")
    if not isinstance(name, str) or not name or "=" in name or "\x00" in name:
        raise ConfigurationError("health.token_env must name a monitoring credential environment variable")
    token = os.environ.get(name, "")
    if not token:
        if required:
            raise ConfigurationError("Production requires a monitoring credential via health.token_env "
                                     "(default TRACKER_HEALTH_TOKEN)")
        return None
    if not token.isascii() or not 32 <= len(token) <= 256 or len(set(token)) < 12 or any(c.isspace() for c in token):
        raise ConfigurationError("Monitoring credential (health.token_env, default TRACKER_HEALTH_TOKEN) "
                                 "must contain 32 to 256 random non-whitespace ASCII characters")
    return hashlib.sha256(token.encode("utf-8")).digest()


class SafeJSONFormatter(logging.Formatter):
    """Allowlist fields: never render messages, arguments, URLs or exception text."""

    def format(self, record):
        event_name = getattr(record, "event", None)
        data = {
            "timestamp": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds"),
            "severity": logging.getLevelName(record.levelno) if record.levelno in (10, 20, 30, 40, 50) else "UNKNOWN",
            "component": record.name if record.name in COMPONENTS else "dependency",
            "event": event_name if isinstance(event_name, str) and event_name in EVENTS else "application_log",
        }
        fields = getattr(record, "event_fields", {})
        if not isinstance(fields, dict):
            fields = {}
        for key in ("duration_ms", "created", "failed", "count", "interval_seconds", "status_code"):
            value = fields.get(key, getattr(record, key, None))
            if type(value) is int and 0 <= value <= 10**12:
                data[key] = value
        if record.exc_info and record.exc_info[0]:
            name = record.exc_info[0].__name__
            data["error_type"] = name if name in ERROR_TYPES else "Exception"
            trace = record.exc_info[2]
            while trace:
                path = Path(trace.tb_frame.f_code.co_filename)
                if path.parent.name == "mailtracker" and path.stem in {
                    "__main__", "web", "pipeline", "sources", "presence", "classifier", "db", "observability"
                }:
                    data["error_site"] = f"{path.name}:{trace.tb_lineno}"
                trace = trace.tb_next
        return json.dumps(data, separators=(",", ":"))


def event(name, level=logging.INFO, *, error=False, **fields):
    logging.getLogger("mailtracker").log(level, name, extra={"event": name, "event_fields": fields}, exc_info=error)


class SafeRotatingHandler(RotatingFileHandler):
    failed = False

    def handleError(self, record):
        self.failed = True
        # Logging's default error handler can disclose the original message/exception.
        fallback = logging.LogRecord("mailtracker", logging.ERROR, "", 0, "", (), None)
        fallback.event = "logging_failed"
        try:
            sys.stderr.write(SafeJSONFormatter().format(fallback) + "\n")
        except OSError:
            pass


@contextmanager
def configured_logging(cfg, *, verbose=False):
    options = cfg.get("logging", {})
    if not isinstance(options, dict):
        raise ConfigurationError("logging must be a configuration mapping")
    maximum = options.get("max_bytes", 5 * 1024 * 1024)
    retention = options.get("backup_count", 5)
    if type(maximum) is not int or not 1 <= maximum <= 1024**3:
        raise ConfigurationError("logging.max_bytes must be an integer from 1 to 1073741824")
    if type(retention) is not int or not 1 <= retention <= 100:
        raise ConfigurationError("logging.backup_count must be an integer from 1 to 100")
    destination = options.get("directory", "data/logs")
    if not isinstance(destination, (str, Path)) or not str(destination).strip():
        raise ConfigurationError("logging.directory must be a non-empty directory path")
    directory = Path(destination)
    if not directory.is_absolute():
        directory = ROOT / directory
    try:
        directory.mkdir(parents=True, exist_ok=True)
        output = SafeRotatingHandler(directory / "application.jsonl", maxBytes=maximum,
                                     backupCount=retention, encoding="utf-8")
    except OSError:
        raise ConfigurationError("Cannot open application log; check logging.directory permissions and disk space") from None
    console = logging.StreamHandler()
    for handler in (output, console):
        handler.setFormatter(SafeJSONFormatter())
    root = logging.getLogger()
    previous = (root.handlers[:], root.level, logging.raiseExceptions)
    children = [(logger, logger.handlers[:], logger.propagate)
                for logger in list(root.manager.loggerDict.values()) if isinstance(logger, logging.Logger)]
    for logger, _, _ in children:
        logger.handlers = []
        logger.propagate = True
    root.handlers = [output, console]
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    logging.raiseExceptions = False
    try:
        yield output
    finally:
        root.handlers, level, logging.raiseExceptions = previous
        root.setLevel(level)
        for logger, handlers, propagate in children:
            logger.handlers = handlers
            logger.propagate = propagate
        output.close()
        console.close()


class WorkerHealth:
    def __init__(self, *, enabled=False, stale_seconds=300, clock=time.monotonic):
        self.enabled = enabled
        self.stale_seconds = stale_seconds
        self.clock = clock
        self.lock = threading.Lock()
        self.thread = None
        self.log_handler = None
        self.activity = clock()
        self.last_activity = None
        self.last_success = None
        self.last_failure = None
        self.cycles = 0
        self.failures = 0
        self.cycle_failed = False
        self.last_cycle_ok = None
        self.terminated = False
        self.expected_stop = False
        self.last_status = None

    def attach(self, thread):
        with self.lock:
            self.thread = thread

    def begin(self):
        with self.lock:
            self.cycle_failed = False
            self.activity, self.last_activity = self.clock(), utc_now()

    def record_failure(self):
        with self.lock:
            self.cycle_failed = True

    def complete(self, success=True):
        with self.lock:
            success = success and not self.cycle_failed
            self.last_cycle_ok = success
            self.cycles += 1
            self.activity, self.last_activity = self.clock(), utc_now()
            if success:
                self.last_success = self.last_activity
            else:
                self.failures += 1
                self.last_failure = self.last_activity
            return success

    def finish(self, *, expected):
        with self.lock:
            self.terminated, self.expected_stop = True, expected

    def snapshot(self):
        with self.lock:
            thread_dead = self.thread is not None and self.thread.ident is not None and not self.thread.is_alive()
            if not self.enabled:
                state = "disabled"
            elif self.terminated or thread_dead:
                state = "stopped" if self.expected_stop else "terminated"
            elif self.clock() - self.activity > self.stale_seconds:
                state = "stale"
            elif self.cycle_failed or self.last_cycle_ok is False:
                state = "degraded"
            elif self.last_success:
                state = "running"
            else:
                state = "starting"
            logging_ok = self.log_handler is None or not self.log_handler.failed
            healthy = state == "running" and logging_ok
            changed = state != self.last_status
            self.last_status = state
            worker = {"enabled": self.enabled, "status": state, "last_activity_at": self.last_activity,
                      "last_success_at": self.last_success, "last_failure_at": self.last_failure,
                      "cycles": self.cycles, "failures": self.failures}
        if changed:
            event("health_recovered" if healthy else "health_degraded", logging.INFO if healthy else logging.WARNING)
        return {"status": "ok" if healthy else (state if logging_ok else "logging_failed"), "web": "ok",
                "logging": "ok" if logging_ok else "failed", "worker": worker}, 200 if healthy else 503


def worker_health(cfg, *, enabled):
    interval = cfg.get("poll_seconds", 120)
    if type(interval) is not int or interval < 0:
        raise ConfigurationError("poll_seconds must be a non-negative integer")
    options = cfg.get("health", {})
    if not isinstance(options, dict):
        raise ConfigurationError("health must be a configuration mapping")
    threshold = options.get("stale_seconds")
    if threshold is None:
        threshold = max(300, 3 * interval)
    if type(threshold) is not int or threshold <= interval:
        raise ConfigurationError("health.stale_seconds must be an integer greater than poll_seconds")
    return WorkerHealth(enabled=enabled, stale_seconds=threshold)
