from __future__ import annotations

import json
import os
import shutil
import subprocess
import uuid
from pathlib import Path

from mediaflow.atomic_file import atomic_write_text
from mediaflow.file_digest import sha256_file
from mediaflow.infrastructure.runtime_paths import RuntimePaths
from mediaflow.infrastructure.subprocess_runner import background_creation_flags


def prepare_subtitle_runtime(paths: RuntimePaths) -> Path:
    """Install the small pinned C subtitle runtime beside the shared media bundle."""
    from scripts.prepare_runtime import _download

    if paths.target.key != "windows-x86_64":
        # Other reviewed bundles provide libass via their native shared library
        # directories/system loader. Windows requires the additional MSYS2 DLLs.
        from mediaflow.infrastructure.libass_api import LibassApi
        return LibassApi.for_paths(paths).path
    lock = Path(__file__).parents[1] / "mediaflow/resources/subtitle-runtime.windows.lock.json"
    catalog = json.loads(lock.read_text(encoding="utf-8"))
    root = paths.runtime_dir / "libass" / paths.target.key
    root.mkdir(parents=True, exist_ok=True)
    tar = shutil.which("tar.exe")
    if tar is None:
        raise RuntimeError("安装 libass 需要 Windows 自带的 tar.exe")
    records = []
    for package in catalog["packages"]:
        cached = paths.runtime_dir / "downloads/libass" / Path(package["url"]).name
        archive = cached if cached.is_file() and sha256_file(cached) == package["sha256"] else _download(
            paths.runtime_dir, url=package["url"], sha256=package["sha256"],
        )
        # Extract only the pinned library/license, never the package's headers,
        # import libraries, developer tools, or an entire media runtime.
        members = [package["library"]]
        if package.get("license"):
            members.append(package["license"])
        extracted = []
        for member in members:
            output = root / (Path(member).name if member == package["library"]
                             else f"COPYING.{package['name']}")
            result = subprocess.run([tar, "-xOf", str(archive), member], capture_output=True,
                                    timeout=30, creationflags=background_creation_flags(), check=True)
            if not result.stdout:
                raise RuntimeError(f"字幕依赖文件为空：{member}")
            if not output.is_file() or output.read_bytes() != result.stdout:
                temporary = output.with_name(f"{output.name}.{uuid.uuid4().hex}.part")
                temporary.write_bytes(result.stdout)
                os.replace(temporary, output)
            extracted.append({"file": output.name, "sha256": sha256_file(output)})
        if package.get("license_url"):
            license_source = paths.runtime_dir / "downloads/libass/COPYING.libass"
            if not license_source.is_file() or sha256_file(license_source) != package["license_sha256"]:
                license_source = _download(paths.runtime_dir, url=package["license_url"],
                                           sha256=package["license_sha256"])
            license_output = root / f"COPYING.{package['name']}"
            if not license_output.is_file() or sha256_file(license_output) != package["license_sha256"]:
                shutil.copyfile(license_source, license_output)
            extracted.append({"file": license_output.name, "sha256": sha256_file(license_output)})
        records.append({"name": package["name"], "version": package["version"],
                        "archive_sha256": package["sha256"], "files": extracted})
    atomic_write_text(root / "installation.json", json.dumps(records, ensure_ascii=False, indent=2))
    from mediaflow.infrastructure.libass_api import LibassApi
    return LibassApi.for_paths(paths).path


def main() -> None:
    from mediaflow.infrastructure.runtime_context import RuntimeContext
    print(prepare_subtitle_runtime(RuntimeContext.discover().paths))


if __name__ == "__main__":
    main()
