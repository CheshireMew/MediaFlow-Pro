from __future__ import annotations

import hashlib
import json
import re
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtGui import QImage

from mediaflow.application.ports import TimelineCompilationDocuments
from mediaflow.atomic_file import atomic_write_text
from mediaflow.domain.clip_transform_projection import sampled_clip_transform_points
from mediaflow.domain.enums import AssetKind, ColorMode, ExportFormat, TrackKind, TransitionKind
from mediaflow.domain.timeline import ClipTransform, TimelineState
from mediaflow.infrastructure.runtime_paths import RuntimePaths
from mediaflow.infrastructure.subprocess_runner import (
    background_creation_flags,
    run_cancellable_streaming,
)

from .export_types import RuntimeExportPreset


@dataclass(frozen=True, slots=True)
class GpuProcessingCapability:
    available: bool
    reason: str | None = None


_probe_lock = threading.Lock()
_probes: dict[str, GpuProcessingCapability] = {}


def gpu_environment(paths: RuntimePaths) -> dict[str, str]:
    environment = paths.mlt_environment()
    environment["QT_OPENGL"] = "desktop"
    if paths.target.operating_system == "windows":
        # qglsl uses an invisible offscreen surface. The generic Qt "offscreen"
        # platform used by headless UI tests cannot create a WGL context.
        environment["QT_QPA_PLATFORM"] = "windows"
    return environment


def gpu_consumer_arguments(target: Path, properties: list[str]) -> list[str]:
    # qglsl owns a context on MLT's render thread. Parallel frame workers have
    # different GL contexts and are unsupported; encoder threads are independent.
    return ["qglsl", "0=avformat", f"0.target={target}",
            *(f"0.{value}" for value in properties), "terminate_on_pause=1", "real_time=-1"]


def probe_gpu_processing(paths: RuntimePaths) -> GpuProcessingCapability:
    melt = paths.melt
    if melt is None or not melt.is_file():
        return GpuProcessingCapability(False, "MLT GPU 合成运行时未安装")
    identity = str(melt.resolve()) + str(melt.stat().st_mtime_ns)
    for directory in (paths.mlt_repository, paths.mlt_root):
        if directory is not None and directory.is_dir():
            identity += str(directory.stat().st_mtime_ns)
    key = hashlib.sha256(identity.encode()).hexdigest()[:20]
    with _probe_lock:
        if key in _probes:
            return _probes[key]
        root = paths.runtime_dir / "cache" / "gpu-processing" / key
        root.mkdir(parents=True, exist_ok=True)
        graph, image_path = root / "probe.mlt", root / "probe.png"
        # A successful encoder open does not prove GPU composition works. Run
        # an actual shader and check its pixel result before selecting this path.
        atomic_write_text(graph, '<mlt producer="color"><profile width="32" height="32" '
            'progressive="1" sample_aspect_num="1" sample_aspect_den="1" '
            'display_aspect_num="1" display_aspect_den="1" frame_rate_num="25" '
            'frame_rate_den="1" colorspace="709"/><producer id="color">'
            '<property name="mlt_service">color</property><property name="resource">blue</property>'
            '<filter><property name="mlt_service">movit.saturation</property>'
            '<property name="saturation">0</property></filter></producer></mlt>')
        try:
            image_path.write_bytes(b"")
            result = run_cancellable_streaming(
                [str(melt), str(graph), "in=0", "out=0", "-consumer",
                 *gpu_consumer_arguments(image_path, ["f=image2", "vcodec=png", "pix_fmt=rgb24",
                                                     "an=1", "update=1"])],
                cwd=paths.require_mlt_root(), env=gpu_environment(paths),
                encoding="utf-8", errors="replace", timeout=25,
                creationflags=background_creation_flags(),
            )
            image = QImage(str(image_path))
            pixel = image.pixelColor(16, 16) if not image.isNull() else None
            valid = (result.returncode == 0 and image.size().width() == 32 and pixel is not None
                     and max(pixel.red(), pixel.green(), pixel.blue())
                     - min(pixel.red(), pixel.green(), pixel.blue()) <= 3
                     and 30 <= pixel.green() <= 130)
            capability = GpuProcessingCapability(valid, None if valid else "GPU 着色器像素校验未通过")
            atomic_write_text(root / "probe.json", json.dumps({
                "available": valid, "reason": capability.reason, "returncode": result.returncode,
                "diagnostic": (result.stderr or result.stdout)[-4000:],
            }, ensure_ascii=False))
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
            capability = GpuProcessingCapability(False, f"GPU 合成不可用：{error}")
        _probes[key] = capability
        return capability


class MltGpuProcessing:
    def __init__(self, paths: RuntimePaths, repository: TimelineCompilationDocuments):
        self.paths, self.repository = paths, repository

    def resolve(
        self, state: TimelineState, preset: RuntimeExportPreset,
    ) -> RuntimeExportPreset:
        if preset.format == ExportFormat.AUDIO or preset.video_processing == "cpu":
            return preset.model_copy(update={"processing_backend": "cpu", "processing_fallback_reason": None})
        reason = self.unsupported_reason(state)
        if reason is None and preset.video_processing == "auto" and self._prefers_parallel_cpu(state, preset):
            return preset.model_copy(update={"processing_backend": "cpu", "processing_fallback_reason": None})
        if reason is None:
            reason = probe_gpu_processing(self.paths).reason
        if reason and preset.video_processing == "gpu":
            raise ValueError(f"无法使用 GPU 合成：{reason}")
        return preset.model_copy(update={
            "processing_backend": "cpu" if reason else "opengl-movit",
            "processing_fallback_reason": reason,
        })

    def _prefers_parallel_cpu(self, state: TimelineState, preset: RuntimeExportPreset) -> bool:
        # A single full-frame source and cached captions benefit from MLT's
        # parallel CPU frame workers. Movit requires one GL context and frame
        # readback before NVENC; reserve that route for layered composition.
        if preset.watermark.enabled or state.transitions:
            return False
        tracks = state.effective_tracks(TrackKind.VIDEO)
        if len(tracks) > 2:
            return False
        track_ids = {track.id for track in tracks}
        video_tracks: set[str] = set()
        for clip in state.clips:
            if clip.track_id not in track_ids:
                continue
            if (clip.transform != ClipTransform() or clip.transform_keyframes
                    or clip.speed_numerator != clip.speed_denominator):
                return False
            asset = self.repository.assets.get_asset(clip.asset_id)
            if asset.kind == AssetKind.VIDEO:
                video_tracks.add(clip.track_id)
            elif not (asset.kind == AssetKind.IMAGE and (asset.metadata.width or 0) <= 4
                      and (asset.metadata.height or 0) <= 4):
                return False
        return len(video_tracks) == 1

    def unsupported_reason(self, state: TimelineState) -> str | None:
        if state.sequence.profile.color_mode != ColorMode.SDR_BT709:
            return "当前 HDR 色调映射需要 CPU 处理"
        if state.sequence.profile.bit_depth > 8:
            return "高于 8 位的项目使用 CPU 合成以保留位深"
        track_ids = {track.id for track in state.effective_tracks(TrackKind.VIDEO)}
        clips = [clip for clip in state.clips if clip.track_id in track_ids]
        for clip in clips:
            asset = self.repository.assets.get_asset(clip.asset_id)
            if asset.metadata.color_transfer in {"smpte2084", "arib-std-b67"}:
                return "HDR 素材的色调映射需要 CPU 处理"
            if any(effect.enabled for effect in clip.visual_effects):
                return "该序列包含尚未提供 GPU 实现的视频效果或蒙版"
            for _frame, transform in sampled_clip_transform_points(clip):
                if transform.rotation or any((transform.crop_left, transform.crop_top,
                                              transform.crop_right, transform.crop_bottom)):
                    return "该序列包含尚未提供 GPU 实现的旋转或裁剪"
        for transition in state.transitions:
            if transition.track_id in track_ids and (
                transition.kind not in {TransitionKind.FADE, TransitionKind.DISSOLVE}
                or transition.parameters
            ):
                return "该序列包含尚未提供 GPU 实现的转场或自定义转场参数"
        return None


def gpu_processing_failure_reason(diagnostic: str) -> str | None:
    if re.search(
        r"(?:opengl|glsl|movit)[^\n]*(?:not supported|unsupported|failed|error|unable|cannot)",
        diagnostic, flags=re.IGNORECASE,
    ):
        return "GPU 合成初始化或运行失败，已改用 CPU 合成"
    return None
