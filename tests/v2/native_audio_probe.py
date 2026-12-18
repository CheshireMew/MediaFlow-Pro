"""Exercise the real native preview's SDL output without using loudspeakers."""

from __future__ import annotations

import ctypes
import json
import sys
import time
from pathlib import Path

import numpy as np
from PySide6.QtCore import QCoreApplication, QEvent, QObject, QUrl
from PySide6.QtGui import QGuiApplication
from PySide6.QtQml import QQmlApplicationEngine

from mediaflow.desktop.app import _qml_dll_search_path
from mediaflow.infrastructure.runtime_context import RuntimeContext


def main() -> None:
    graph = Path(sys.argv[1])
    output = Path(sys.argv[2])
    paths = RuntimeContext.discover().paths
    app = QGuiApplication([])
    engine = QQmlApplicationEngine()
    engine.addImportPath(str(paths.native_qml))
    with _qml_dll_search_path():
        engine.loadData(
            b"""import QtQuick
import QtQuick.Controls
import MediaFlow.Native 1.0
ApplicationWindow {
    visible: true; width: 320; height: 180
    MltPreviewItem { objectName: "preview"; anchors.fill: parent }
}""",
            QUrl(),
        )
    assert engine.rootObjects()
    window = engine.rootObjects()[0]
    preview = window.findChild(QObject, "preview")
    assert preview is not None
    for name, value in (
        ("runtimeRoot", paths.mlt_root),
        ("mltLibrary", paths.mlt_library),
        ("mltRepository", paths.mlt_preview_repository),
        ("mltData", paths.mlt_data),
    ):
        preview.setProperty(name, str(value))
    preview.setProperty("source", str(graph))

    def pump(seconds: float) -> None:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            QCoreApplication.processEvents()
            time.sleep(0.005)

    deadline = time.monotonic() + 10
    while preview.property("duration") <= 0 and time.monotonic() < deadline:
        pump(0.01)
    assert preview.property("duration") > 0, preview.property("errorString")
    mlt = ctypes.CDLL(str(paths.mlt_library))
    mlt.mlt_log_set_level(32)
    sdl = ctypes.CDLL(str(paths.mlt_root / "SDL2.dll"))
    sdl.SDL_GetCurrentAudioDriver.restype = ctypes.c_char_p
    sdl.SDL_WasInit.argtypes = [ctypes.c_uint32]
    sdl.SDL_WasInit.restype = ctypes.c_uint32
    records: list[dict] = []

    def phase(name: str, action, seconds: float = 2.0) -> None:
        # Keep SDL's environment unchanged while its device is alive. Each
        # restart overwrites the capture; read it only after closing the device.
        if not preview.property("playing"):
            preview.play()
            pump(0.3)
        start = int(preview.property("position"))
        action()
        pump(seconds)
        assert sdl.SDL_GetCurrentAudioDriver() == b"disk", (
            name, preview.property("position"), preview.property("playing"),
            preview.property("buffering"), preview.property("errorString"),
        )
        assert preview.property("errorString") == ""
        assert preview.property("playing")
        records.append({
            "name": name,
            "start": start,
            "position": int(preview.property("position")),
            "rate": float(preview.property("playbackRate")),
            "seconds": seconds,
        })
        preview.pause()
        deadline = time.monotonic() + 3
        while sdl.SDL_WasInit(0x10) and time.monotonic() < deadline:
            pump(0.01)
        pump(0.05)
        pcm = np.fromfile(output / "43", dtype="<i2").astype(float) / 32768
        mono = pcm.reshape(-1, 2).mean(axis=1)
        middle = mono[24000:-9600]
        windows = middle[:len(middle) // 960 * 960].reshape(-1, 960)
        rms = np.sqrt(np.mean(windows ** 2, axis=1))
        tail = mono[-24000:]
        power = np.abs(np.fft.rfft(tail * np.hanning(len(tail)))) ** 2
        frequencies = np.fft.rfftfreq(len(tail), 1 / 48000)
        band = (frequencies > 150) & (frequencies < 1500)
        records[-1].update({
            "sample_count": len(middle),
            "audible_fraction": float(np.mean(rms > 0.005)),
            "rms": rms.tolist(),
            "frequency": float(np.sum(frequencies[band] * power[band]) / np.sum(power[band])),
        })
        print(json.dumps({k: v for k, v in records[-1].items() if k != "rms"}), flush=True)

    try:
        phase("start", preview.play, 3.0)
        phase("seek-forward", lambda: preview.seek(450))
        phase("seek-start", lambda: preview.seek(0), 3.0)
        for rate in (0.5, 1.5, 2.0, 3.0, 4.0, 1.0):
            phase(f"rate-{rate}", lambda rate=rate: preview.setProperty("playbackRate", rate))
        preview.pause()
        pump(0.3)
        phase("resume", preview.play)
        phase("restart", lambda: (preview.pause(), preview.seek(0), preview.playRange(0, 750)))
    finally:
        preview.pause()
        preview.setProperty("source", "")
        pump(0.5)
        window.close()
        engine.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        app.processEvents()
    (output / "audio-probe.json").write_text(json.dumps(records), encoding="utf-8")


if __name__ == "__main__":
    main()
