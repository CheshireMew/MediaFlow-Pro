from __future__ import annotations

import hashlib
import json
import os
import shutil
import uuid
import xml.etree.ElementTree as ET
from dataclasses import asdict
from pathlib import Path

from mediaflow.atomic_file import atomic_write_text
from mediaflow.domain.exports import ExportPreset
from mediaflow.domain.progress import OperationProgress
from mediaflow.domain.timeline import TimelineState
from mediaflow.file_digest import sha256_file
from mediaflow.infrastructure.file_fingerprint import fingerprint_file
from mediaflow.infrastructure.mlt.export_service import MltExportService
from mediaflow.infrastructure.mlt.export_types import ExportResult


class ExportRecoveryStore:
    """Keep one verified encoded artifact until its delivery transaction commits."""

    def __init__(self, project_dir: Path) -> None:
        self.root = project_dir / "generated" / "export-recovery"

    def _directory(self, output: Path) -> Path:
        digest = hashlib.sha256(os.path.normcase(str(output.resolve())).encode()).hexdigest()[:24]
        return self.root / digest

    @staticmethod
    def identity(
        state: TimelineState, preset: ExportPreset, revision: int, exporter: MltExportService,
    ) -> dict:
        return {
            "sequence_id": state.sequence.id, "content_revision": revision,
            "timeline_revision": state.sequence.timeline_revision,
            "preset": preset.model_dump(mode="json", exclude={"id", "name", "quality_check_profile"}),
            "execution": exporter.execution_identity(preset),
        }

    def save(self, result: ExportResult, identity: dict) -> str:
        directory = self._directory(result.output_path)
        directory.mkdir(parents=True, exist_ok=True)
        token = uuid.uuid4().hex
        destination = directory / ("encoded" + result.output_path.suffix)
        temporary = directory / (token + result.output_path.suffix)
        try:
            try:
                temporary.hardlink_to(result.output_path)
            except OSError:
                size = result.output_path.stat().st_size
                if shutil.disk_usage(directory).free < size + 64 * 1024 * 1024:
                    raise OSError("Insufficient space to preserve the encoded export for recovery") from None
                shutil.copyfile(result.output_path, temporary)
            temporary.replace(destination)
        finally:
            temporary.unlink(missing_ok=True)
        dependencies = {result.project_graph_path.resolve()}
        for property_element in ET.parse(result.project_graph_path).iter("property"):
            text = property_element.text or ""
            try:
                path = Path(text)
                if path.is_absolute() and path.is_file():
                    dependencies.add(path.resolve())
                    if property_element.get("name") == "mediaflow:subtitle_sequence_manifest":
                        manifest = json.loads(path.read_text(encoding="utf-8"))
                        dependencies.update((path.parent / item["name"]).resolve()
                                            for item in manifest["files"])
            except (OSError, ValueError):
                continue
        payload = {
            "version": 1, "token": token, "identity": identity,
            "encoded": destination.name, "sha256": sha256_file(destination),
            "size": destination.stat().st_size,
            "dependencies": {str(path): fingerprint_file(path).model_dump(mode="json")
                             for path in sorted(dependencies)},
            "result": asdict(result),
        }
        atomic_write_text(directory / "receipt.json", json.dumps(payload, default=str, ensure_ascii=False))
        return token

    def restore(
        self, state: TimelineState, preset: ExportPreset, output: Path,
        identity: dict, exporter: MltExportService, *, overwrite: bool, progress,
        check_cancelled,
    ) -> tuple[ExportResult, str] | None:
        directory = self._directory(output)
        try:
            payload = json.loads((directory / "receipt.json").read_text(encoding="utf-8"))
            if payload["version"] != 1 or payload["identity"] != identity:
                return None
            source = directory / payload["encoded"]
            if source.stat().st_size != payload["size"] or sha256_file(source) != payload["sha256"]:
                return None
            for name, expected in payload["dependencies"].items():
                check_cancelled()
                if fingerprint_file(name).model_dump(mode="json") != expected:
                    return None
        except (OSError, KeyError, ValueError):
            return None
        check_cancelled()
        progress(OperationProgress.indeterminate("export_reusing"))
        published, probe, subtitles = exporter.publish_existing(
            state, preset, source, output, overwrite=overwrite,
        )
        saved = payload["result"]
        return ExportResult(
            output_path=published, project_graph_path=Path(saved["project_graph_path"]),
            probe=probe, subtitle_files=subtitles,
            start_frame=saved["start_frame"], end_frame=saved["end_frame"],
            requested_video_codec=saved["requested_video_codec"],
            actual_video_codec=saved["actual_video_codec"],
            hardware_fallback_reason=saved["hardware_fallback_reason"],
            hardware_failure_details=saved["hardware_failure_details"],
            archived_failed_outputs=tuple(Path(path) for path in saved["archived_failed_outputs"]),
            processing_backend=saved["processing_backend"],
            processing_fallback_reason=saved["processing_fallback_reason"],
            subtitle_renderer=saved["subtitle_renderer"],
        ), payload["token"]

    def complete(self, output: Path, token: str) -> None:
        directory = self._directory(output)
        receipt = directory / "receipt.json"
        try:
            payload = json.loads(receipt.read_text(encoding="utf-8"))
            if payload["token"] != token:
                return
            (directory / payload["encoded"]).unlink(missing_ok=True)
            receipt.unlink(missing_ok=True)
            directory.rmdir()
        except (OSError, KeyError, ValueError):
            # A committed delivery remains successful if cache cleanup is deferred.
            return
