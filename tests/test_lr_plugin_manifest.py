"""Verify Lightroom plugin Info.lua and export preset identifiers stay aligned."""

from __future__ import annotations

import re
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent.parent / "plugins" / "LRDevelopAgent.lrplugin"


def test_lr_export_preset_matches_info_lua_identifier_and_title() -> None:
    info_lua = (PLUGIN_DIR / "Info.lua").read_text(encoding="utf-8")
    preset = (PLUGIN_DIR / "PalantirEditPreset.lrtemplate").read_text(encoding="utf-8")

    id_match = re.search(r"LrToolkitIdentifier\s*=\s*['\"]([^'\"]+)['\"]", info_lua)
    assert id_match is not None, "LrToolkitIdentifier missing from Info.lua"
    toolkit_id = id_match.group(1)

    title_match = re.search(
        r"LrExportServiceProvider\s*=\s*\{[^}]*title\s*=\s*['\"]([^'\"]+)['\"]",
        info_lua,
        re.DOTALL,
    )
    assert title_match is not None, "LrExportServiceProvider.title missing from Info.lua"
    provider_title = title_match.group(1)

    for key in ("LR_exportServiceProvider", "exportServiceProvider"):
        m = re.search(rf'\b{key}\s*=\s*"([^"]+)"', preset)
        assert m is not None, f"{key} missing from PalantirEditPreset.lrtemplate"
        assert m.group(1) == toolkit_id, (
            f"{key}={m.group(1)!r} does not match Info.lua LrToolkitIdentifier={toolkit_id!r}"
        )

    for key in ("LR_exportServiceProviderTitle", "exportServiceProviderTitle"):
        m = re.search(rf'\b{key}\s*=\s*"([^"]+)"', preset)
        assert m is not None, f"{key} missing from PalantirEditPreset.lrtemplate"
        assert m.group(1) == provider_title
