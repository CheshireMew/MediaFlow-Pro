from __future__ import annotations

import logging
import re
import sys
from threading import Lock

from PySide6.QtCore import QtMsgType, qFormatLogMessage, qInstallMessageHandler

_addresses = re.compile(r"(?<= @ )(?:0x)?[0-9a-fA-F]+|(?<=\()0x[0-9a-fA-F]+")
_lock = Lock()
_reported: set[tuple[QtMsgType, str, str]] = set()
_installed = False
_previous_handler = None


def _handle_message(kind, context, message: str) -> None:
    if kind in {QtMsgType.QtWarningMsg, QtMsgType.QtCriticalMsg}:
        key = kind, context.category or "default", _addresses.sub("<object>", message)
        with _lock:
            if key in _reported:
                return
            _reported.add(key)
    severity = {
        QtMsgType.QtDebugMsg: logging.DEBUG,
        QtMsgType.QtInfoMsg: logging.INFO,
        QtMsgType.QtWarningMsg: logging.WARNING,
        QtMsgType.QtCriticalMsg: logging.ERROR,
        QtMsgType.QtFatalMsg: logging.CRITICAL,
    }[kind]
    logging.getLogger("mediaflow.qt").log(severity, "%s: %s", context.category or "default", message)
    if _previous_handler is not None:
        _previous_handler(kind, context, message)
    elif sys.stderr is not None:
        sys.stderr.write(qFormatLogMessage(kind, context, message) + "\n")
        sys.stderr.flush()


def install_qt_logging() -> None:
    global _installed, _previous_handler
    if _installed:
        return
    _previous_handler = qInstallMessageHandler(_handle_message)
    _installed = True


def shutdown_qt_logging() -> None:
    global _installed, _previous_handler
    if not _installed:
        return
    qInstallMessageHandler(_previous_handler)
    _previous_handler = None
    _installed = False
    with _lock:
        _reported.clear()
