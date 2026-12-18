"""Measure playback in the complete editor, including concurrent media work.

Only the input project's SQLite metadata is copied. Media stays referenced at
its original location, and all edits/settings/outputs belong to the test run.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import threading
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_BACKEND", "software")

import psutil
from PySide6.QtCore import QCoreApplication, QEvent, QEventLoop, Qt, QTimer
from PySide6.QtGui import QGuiApplication
from PySide6.QtQml import QQmlExpression
from PySide6.QtQuick import QQuickItem, QQuickWindow
from shiboken6 import getCppPointer, wrapInstance

from mediaflow.atomic_file import atomic_write_text
from mediaflow.desktop.app import configure_application_font, configure_application_identity, create_engine
from mediaflow.infrastructure.ffmpeg_runner import FfmpegRunner
from mediaflow.infrastructure.project_repository import ProjectRepository
from mediaflow.infrastructure.runtime_context import RuntimeContext
from mediaflow.operation_cancellation import OperationCancelled
from mediaflow.service.client import shutdown_sync_service
from mediaflow.service.desktop_application_proxy import DesktopEditorApplication
from mediaflow.service.discovery import ServiceDiscovery, ServicePaths
from scripts.run_artifacts import verification_run


def copy_project_metadata(source: Path, destination: Path) -> None:
    destination.mkdir()
    with sqlite3.connect((source / "project.mfp").as_uri() + "?mode=ro", uri=True) as original:
        with sqlite3.connect(destination / "project.mfp") as copied:
            original.backup(copied)
    with ProjectRepository.open(source, writable=False) as repository:
        paths = {
            asset.id: str(repository.assets.resolve_asset_path(asset))
            for asset in repository.assets.list_assets()
        }
    with ProjectRepository.open(destination, writable=True) as repository:
        for asset in repository.assets.list_assets():
            repository.assets.update_asset(
                asset.model_copy(update={"path": paths[asset.id], "managed": False}),
            )


def find_visual(root: QQuickItem, name: str) -> QQuickItem | None:
    pending = [root]
    while pending:
        item = pending.pop()
        if item.objectName() == name:
            return item
        pending.extend(item.childItems())
    return None


def pump(seconds: float) -> None:
    loop = QEventLoop()
    QTimer.singleShot(max(1, int(seconds * 1000)), loop.quit)
    loop.exec()


def wait_for(predicate, timeout: float = 15) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= deadline:
            raise TimeoutError("Full editor performance condition did not become ready")
        pump(0.01)


def percentile(values: list[float], quantile: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(len(ordered) * quantile))] if ordered else 0.0


def verify(source: Path, root: Path, background_source: Path | None, seconds: float) -> dict:
    project_dir = root / "Playback Project"
    copy_project_metadata(source.resolve(), project_dir)
    configure_application_identity()
    app = QGuiApplication.instance() or QGuiApplication([])
    configure_application_font(app)
    api = DesktopEditorApplication()
    engine, controllers = create_engine(app, api)
    window = wrapInstance(getCppPointer(engine.rootObjects()[0])[0], QQuickWindow)
    window.setWidth(1880)
    window.setHeight(1032)
    errors: list[str] = []
    controllers.workspace.errorOccurred.connect(errors.append)
    heartbeat: list[float] = []
    previous = [time.monotonic()]
    timer = QTimer(engine)
    timer.setTimerType(Qt.TimerType.PreciseTimer)
    timer.setInterval(20)

    def tick() -> None:
        now = time.monotonic()
        heartbeat.append(now - previous[0])
        previous[0] = now

    timer.timeout.connect(tick)
    timer.start()
    results: list[dict] = []
    encoding_cancel = threading.Event()
    encoding_errors: list[str] = []
    encoder: threading.Thread | None = None
    process = psutil.Process()
    report: dict = {"project": str(source), "display_scale": os.environ.get("QT_SCALE_FACTOR", "1")}
    try:
        started = time.monotonic()
        controllers.workspace_project.openProject(str(project_dir))
        wait_for(lambda: controllers.workspace.hasProject)
        project = controllers.session.state.binding.require_current()
        main_id = project.get_project().main_sequence_id
        main = project.timeline(main_id).state
        before = next((s for s in project.list_sequences() if s.cut_comparison is not None), None)
        controllers.workspace_sequence.selectSequence(main_id)
        wait_for(lambda: controllers.workspace.previewStatus == "ready")
        viewport = find_visual(window.contentItem(), "previewViewport")
        player = find_visual(window.contentItem(), "previewPlayer")
        workspace = find_visual(window.contentItem(), "workspace")
        assert viewport is not None and player is not None and workspace is not None
        wait_for(lambda: player.property("duration") == main.duration_frames)
        report["open_to_picture_seconds"] = time.monotonic() - started
        fps = main.sequence.profile.fps
        frame = max(0, min(main.duration_frames - int(fps * 20), main.duration_frames // 3))
        report["initial_rss_bytes"] = process.memory_info().rss

        def invoke(expression: str) -> None:
            command = QQmlExpression(engine.rootContext(), viewport, expression)
            command.evaluate()
            if command.hasError():
                raise RuntimeError(command.error().toString())

        def phase(name: str, sequence_id: str, at_frame: int, rate: float) -> None:
            invoke("pause()")
            controllers.workspace_sequence.selectSequence(sequence_id)
            duration = project.timeline(sequence_id).duration_frames
            wait_for(lambda: controllers.workspace.previewStatus == "ready"
                     and player.property("duration") == duration)
            controllers.workspace_settings.setPreviewPlaybackRate(rate)
            seek_started = time.monotonic()
            invoke(f"seek({at_frame})")
            wait_for(lambda: player.property("position") == at_frame)
            seek_seconds = time.monotonic() - seek_started
            invoke(f"playPreviewFrom({at_frame})")
            wait_for(lambda: player.property("playing") and player.property("position") > at_frame)
            pump(0.3)
            first = player.property("position")
            presented: list[float] = []
            def handler() -> None:
                presented.append(time.monotonic())

            player.positionChanged.connect(handler)
            heartbeat.clear()
            previous[0] = time.monotonic()
            started = time.monotonic()
            pump(seconds)
            elapsed = time.monotonic() - started
            last = player.property("position")
            player.positionChanged.disconnect(handler)
            actual_rate = (last - first) / (fps * elapsed)
            size = player.property("frameSize")
            intervals = [b - a for a, b in zip(presented, presented[1:], strict=False)]
            result = {
                "case": name, "requested_rate": rate, "actual_rate": actual_rate,
                "seek_seconds": seek_seconds, "sample_seconds": elapsed,
                "image_pixels": [size.width(), size.height()], "delivered_pictures": len(presented),
                "picture_gap_p95_seconds": percentile(intervals, 0.95),
                "gui_gap_p95_seconds": percentile(heartbeat, 0.95),
                "gui_gap_max_seconds": max(heartbeat, default=0),
                "rss_bytes": process.memory_info().rss, "error": player.property("errorString"),
                "passed": abs(actual_rate / rate - 1) <= 0.10
                and len(presented) >= seconds * min(fps, 30) * 0.65
                and not player.property("errorString")
                and percentile(heartbeat, 0.95) <= 0.08
                and percentile(intervals, 0.95) <= max(0.10, 2.5 / fps),
            }
            results.append(result)
            print(json.dumps(result, ensure_ascii=False), flush=True)
            invoke("pause()")

        phase("edited-1x", main_id, frame, 1.0)
        phase("edited-2x", main_id, frame, 2.0)
        if before is not None:
            original_frame = before.cut_comparison.original_frame(frame)
            phase("before-2x", before.id, original_frame, 2.0)
            phase("before-4x", before.id, original_frame, 4.0)
            phase("switch-back-2x", main_id, frame, 2.0)
        if background_source is not None:
            paths = RuntimeContext.discover().paths

            def encode() -> None:
                def cancelled() -> None:
                    if encoding_cancel.is_set():
                        raise OperationCancelled("Performance measurement completed")
                try:
                    result = FfmpegRunner(paths.ffmpeg).run([
                        "-y", "-v", "error", "-stream_loop", "-1", "-i", str(background_source),
                        "-t", "90", "-c:v", "libx264", "-preset", "slow", "-crf", "28", "-c:a", "aac",
                        str(root / "concurrent-encoding.mp4"),
                    ], check_cancelled=cancelled, timeout=120)
                    if result.returncode:
                        encoding_errors.append(result.stderr)
                except OperationCancelled:
                    pass
                except Exception as error:
                    encoding_errors.append(str(error))

            encoder = threading.Thread(target=encode, name="performance-encoder")
            encoder.start()
            pump(0.5)
            phase("concurrent-encoding-2x", before.id if before else main_id,
                  before.cut_comparison.original_frame(frame) if before else frame, 2.0)
            encoding_cancel.set()
            encoder.join(timeout=5)
            if encoder.is_alive() or encoding_errors:
                raise RuntimeError(f"Concurrent encoder did not stop cleanly: {encoding_errors}")
        phase("after-encoding-1x", main_id, frame, 1.0)
        asset = next(asset for asset in project.list_assets() if asset.kind.value == "video")
        monitor_started = time.monotonic()
        controllers.media.openSourceMonitor(asset.id)
        workspace.setProperty("previewMode", "source")
        source_duration = controllers.media.sourceMonitorData["durationFrames"]
        wait_for(lambda: player.property("duration") == source_duration)
        source_frame = source_duration // 3
        invoke(f"seek({source_frame})")
        wait_for(lambda: player.property("position") == source_frame)
        report["source_monitor_seconds"] = time.monotonic() - monitor_started
        invoke(f"playPreviewFrom({source_frame})")
        wait_for(lambda: player.property("playing") and player.property("position") > source_frame)
        pump(0.3)
        invoke("pause()")
        workspace.setProperty("previewMode", "program")
        wait_for(lambda: player.property("duration") == main.duration_frames)
        seek_started = time.monotonic()
        for fraction in (0.7, 0.1, 0.9, 0.25):
            invoke(f"seek({int(main.duration_frames * fraction)})")
        target = int(main.duration_frames * 0.25)
        wait_for(lambda: player.property("position") == target)
        report["rapid_seek_seconds"] = time.monotonic() - seek_started
        baseline = process.memory_info().rss
        handles_before = process.num_handles() if os.name == "nt" else process.num_fds()
        for _ in range(3):
            for sequence in (before, main.sequence) if before else (main.sequence,):
                controllers.workspace_sequence.selectSequence(sequence.id)
                duration = project.timeline(sequence.id).duration_frames
                wait_for(lambda duration=duration: controllers.workspace.previewStatus == "ready"
                         and player.property("duration") == duration)
                pump(0.1)
        report["repeated_switch_memory_growth_bytes"] = max(0, process.memory_info().rss - baseline)
        handles_after = process.num_handles() if os.name == "nt" else process.num_fds()
        report["repeated_switch_handle_growth"] = handles_after - handles_before
        pump(0.5)
        cpu_before = process.cpu_times()
        idle_started = time.monotonic()
        pump(2)
        cpu_after = process.cpu_times()
        report["paused_cpu_core_percent"] = (
            (cpu_after.user + cpu_after.system - cpu_before.user - cpu_before.system)
            / (time.monotonic() - idle_started) * 100
        )
        report["cases"] = results
        report["errors"] = errors
        report["passed"] = all(case["passed"] for case in results) and not errors
        report["passed"] &= report["repeated_switch_memory_growth_bytes"] < 256 * 1024**2
        report["passed"] &= report["repeated_switch_handle_growth"] < 32
    finally:
        encoding_cancel.set()
        if encoder is not None:
            encoder.join(timeout=5)
        timer.stop()
        controllers.shutdown()
        window.close()
        engine.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        discovery = ServiceDiscovery.read(ServicePaths.discover().discovery)
        shutdown_sync_service(when_idle=True)
        wait_for(lambda: not discovery.belongs_to_live_process(), timeout=5)
        report["service_exited"] = not discovery.belongs_to_live_process()
    report["passed"] &= report["service_exited"]
    atomic_write_text(
        root / "editor-playback-performance.json", json.dumps(report, ensure_ascii=False, indent=2),
    )
    return report


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--project", type=Path, required=True)
    parser.add_argument("--root", type=Path)
    parser.add_argument("--background-source", type=Path)
    parser.add_argument("--sample-seconds", type=float, default=4)
    args = parser.parse_args()
    if args.sample_seconds < 3:
        raise ValueError("Playback measurement needs at least three seconds per case")
    with verification_run("editor-playback-performance", explicit_root=args.root) as root:
        report = verify(args.project, root, args.background_source, args.sample_seconds)
        if not report["passed"]:
            raise RuntimeError(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
