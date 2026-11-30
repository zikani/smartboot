"""
Structured logging for SmartBoot with rotating file output and GUI listener hooks.
"""

from __future__ import annotations

import logging
import os
import tempfile
import threading
from logging.handlers import RotatingFileHandler
from typing import Callable, List


_LISTENERS: List[Callable[[str], None]] = []
_LOCK = threading.Lock()


class _CallbackHandler(logging.Handler):
    """Forwards formatted log lines to registered GUI/observer callbacks."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
        except Exception:
            return
        with _LOCK:
            listeners = list(_LISTENERS)
        for cb in listeners:
            try:
                cb(msg)
            except Exception:
                pass


def add_log_listener(callback: Callable[[str], None]) -> None:
    """Register a callback invoked with each formatted log message."""
    with _LOCK:
        if callback not in _LISTENERS:
            _LISTENERS.append(callback)


def remove_log_listener(callback: Callable[[str], None]) -> None:
    """Unregister a previously registered log listener."""
    with _LOCK:
        if callback in _LISTENERS:
            _LISTENERS.remove(callback)


def _resolve_log_path() -> str:
    xdg = os.environ.get("XDG_STATE_HOME") or os.path.join(
        os.path.expanduser("~"), ".local", "state"
    )
    log_dir = os.path.join(xdg, "smartboot")
    try:
        os.makedirs(log_dir, exist_ok=True)
        test_path = os.path.join(log_dir, "smartboot.log")
        with open(test_path, "a", encoding="utf-8"):
            pass
        return test_path
    except OSError:
        fallback = os.path.join(tempfile.gettempdir(), "smartboot.log")
        return fallback


def setup_logger(
    name: str = "smartboot",
    level: int = logging.DEBUG,
    enable_file: bool = True,
) -> logging.Logger:
    """Create or return the configured SmartBoot logger."""
    log = logging.getLogger(name)
    if log.handlers:
        return log

    log.setLevel(level)
    log.propagate = False

    fmt = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    stream_handler = logging.StreamHandler()
    stream_handler.setLevel(logging.INFO)
    stream_handler.setFormatter(fmt)
    log.addHandler(stream_handler)

    cb_handler = _CallbackHandler()
    cb_handler.setLevel(logging.DEBUG)
    cb_handler.setFormatter(
        logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%H:%M:%S")
    )
    log.addHandler(cb_handler)

    if enable_file:
        try:
            file_handler = RotatingFileHandler(
                _resolve_log_path(),
                maxBytes=2 * 1024 * 1024,
                backupCount=3,
                encoding="utf-8",
            )
            file_handler.setLevel(logging.DEBUG)
            file_handler.setFormatter(fmt)
            log.addHandler(file_handler)
        except OSError:
            pass

    return log


default_logger = setup_logger()
