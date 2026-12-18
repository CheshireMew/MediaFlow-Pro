from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import qCritical, qInfo, qInstallMessageHandler, qWarning
from shiboken6 import delete

from mediaflow.desktop.controllers import EditorControllers
from mediaflow.desktop.qt_logging import install_qt_logging, shutdown_qt_logging
from mediaflow.infrastructure.application_logging import (
    configure_application_logging,
    shutdown_application_logging,
)


def test_qt_warnings_are_reported_once_across_threads_and_restore_the_previous_handler(
    tmp_path: Path, qapp,
) -> None:
    forwarded: list[str] = []
    previous = qInstallMessageHandler(lambda kind, context, message: forwarded.append(message))
    log_path = configure_application_logging(tmp_path)
    try:
        install_qt_logging()
        install_qt_logging()
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(lambda _: qWarning("repeated-warning"), range(40)))
        qWarning("Object(0x12345abc) failed")
        qWarning("Object(0x67890def) failed")
        qWarning("error code 0x80070001")
        qWarning("error code 0x80070002")
        qCritical("a different failure")
        qInfo("progress")
        qInfo("progress")
        assert forwarded == [
            "repeated-warning", "Object(0x12345abc) failed", "error code 0x80070001",
            "error code 0x80070002", "a different failure", "progress", "progress",
        ]
        content = log_path.read_text(encoding="utf-8")
        assert content.count("repeated-warning") == 1
        assert content.count("Object(") == 1
        assert "error code 0x80070001" in content
        assert "error code 0x80070002" in content
        assert "a different failure" in content
        shutdown_qt_logging()
        qWarning("previous-handler-restored")
        assert forwarded[-1] == "previous-handler-restored"
    finally:
        shutdown_qt_logging()
        shutdown_application_logging()
        qInstallMessageHandler(previous)


def test_shutdown_after_qt_destroyed_the_focus_receiver_does_not_disconnect_a_null_object(qapp) -> None:
    messages: list[str] = []
    previous = qInstallMessageHandler(lambda kind, context, message: messages.append(message))
    controllers = EditorControllers()
    try:
        delete(controllers.session.lifecycle)
        controllers.shutdown()
        controllers.shutdown()
        assert not any("Unexpected nullptr parameter" in message for message in messages)
    finally:
        qInstallMessageHandler(previous)
