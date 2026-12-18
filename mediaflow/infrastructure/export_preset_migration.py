from __future__ import annotations


def upgrade_export_presets(value):
    """Convert persisted v1 presets, including presets nested in historical tasks."""
    if isinstance(value, list):
        return [upgrade_export_presets(item) for item in value]
    if not isinstance(value, dict):
        return value
    value = {key: upgrade_export_presets(item) for key, item in value.items()}
    if "burn_subtitle_track_id" in value:
        track_id = value.pop("burn_subtitle_track_id")
        style = value.pop("subtitle_style", None)
        value["version"] = 2
        value["subtitle_burn_in"] = [{"track_id": track_id, "style": style}] if track_id else []
    return value
