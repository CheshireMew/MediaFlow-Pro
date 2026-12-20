from pathlib import Path
from types import SimpleNamespace

import pytest

from mediaflow.infrastructure import subtitle_bitmap_cache


@pytest.mark.parametrize("variable", ["SystemRoot", "WINDIR"])
def test_font_identity_uses_configured_windows_fonts_and_keeps_bundled_fonts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    variable: str,
) -> None:
    monkeypatch.setattr(subtitle_bitmap_cache, "os", SimpleNamespace(name="nt"))
    monkeypatch.delenv("SystemRoot", raising=False)
    monkeypatch.delenv("WINDIR", raising=False)
    bundled = tmp_path / "Bundled.ttf"
    bundled.write_bytes(b"bundled")
    monkeypatch.setattr(subtitle_bitmap_cache, "BUNDLED_SUBTITLE_FONTS", {"Bundled": bundled})
    bundled_only = subtitle_bitmap_cache.subtitle_font_identity()

    windows_root = tmp_path / "windows"
    monkeypatch.setenv(variable, str(windows_root))
    assert subtitle_bitmap_cache.subtitle_font_identity() == bundled_only

    fonts = windows_root / "Fonts"
    fonts.mkdir(parents=True)
    system = fonts / "System.ttf"
    system.write_bytes(b"system")
    with_system_font = subtitle_bitmap_cache.subtitle_font_identity()
    assert with_system_font != bundled_only

    bundled.write_bytes(b"updated bundled font")
    assert subtitle_bitmap_cache.subtitle_font_identity() != with_system_font
    assert subtitle_bitmap_cache.subtitle_font_identity() != bundled_only
