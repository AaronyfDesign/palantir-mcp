from __future__ import annotations

import base64
import struct
from pathlib import Path
from xml.etree.ElementTree import Element, SubElement, tostring

from palantir_mcp.nx_host import validate_nx_targets
from palantir_mcp.nx_sidecar import (
    NXSidecarError,
    inspect_nx_sidecar,
    read_nx_sidecar,
    sidecar_path,
    write_nx_sidecar,
)


def _filter(root: Element, filter_id: str) -> Element:
    node = SubElement(root, "filter", {"id": filter_id})
    SubElement(node, "active").text = "false"
    return SubElement(node, "parameters")


def _named(params: Element, tag: str, name: str, value: str) -> None:
    SubElement(params, tag, {"name": name}).text = value


def _plain(params: Element, tag: str, value: str) -> None:
    SubElement(params, tag).text = value


def _sample_sidecar(photo: Path) -> Path:
    root = Element("userData")
    _filter(root, "nikon::ColorShift")

    exposure = _filter(root, "nikon::ExposureSettings")
    _plain(exposure, "ApplyGain", "false")
    _plain(exposure, "Gain", "0")
    _plain(exposure, "SaturationAdjustment", "0")

    wb = _filter(root, "nikon::WhiteBalance")
    blob = bytearray(57)
    struct.pack_into("<i", blob, 24, 5400)
    _named(wb, "integer", "version", "9")
    _named(wb, "binary", "Data", base64.b64encode(blob).decode("ascii"))

    brightness = _filter(root, "nikon::Brightness")
    _plain(brightness, "brightness", "0")
    contrast = _filter(root, "nikon::QuickFixContrast")
    _named(contrast, "integer", "QuickFixContrast", "0")
    active = _filter(root, "nikon::ActiveDLighting")
    _named(active, "integer", "HighlightProtection", "0")
    _named(active, "integer", "ShadowProtection", "0")
    dlighting = _filter(root, "nikon::DLightingHS")
    _plain(dlighting, "shadowAdjustment", "0")
    dehaze = _filter(root, "nikon::Dehaze")
    _plain(dehaze, "level", "5")
    booster = _filter(root, "nikon::ColorBooster")
    _named(booster, "integer", "ColorBooster.active", "0")
    _named(booster, "integer", "ColorBooster.slLevel", "0")

    inner = tostring(root, encoding="unicode")
    escaped = inner.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    outer = (
        '<?xpacket begin="﻿" id="W5M0MpCehiHzreSzNTczkc9d"?>\n'
        '<x:xmpmeta xmlns:x="adobe:ns:meta/">'
        '<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
        '<rdf:Description xmlns:nine="http://ns.nikon.com/nine/1.0/">'
        f"<nine:NineEdits>{escaped}</nine:NineEdits>"
        "</rdf:Description></rdf:RDF></x:xmpmeta>"
    )
    path = sidecar_path(photo)
    path.parent.mkdir(parents=True)
    path.write_text(outer, encoding="utf-8")
    return path


def test_read_and_write_nx_sidecar_roundtrip(tmp_path: Path) -> None:
    photo = tmp_path / "DSC_0001.NEF"
    photo.write_bytes(b"fake raw")
    path = _sample_sidecar(photo)
    original = path.read_bytes()

    params, _ = read_nx_sidecar(photo)
    assert params["Exposure"] == 0
    assert params["WhiteBalanceAdjust"] == 5400
    assert params["Dehaze"] == 5

    result = write_nx_sidecar(
        photo,
        {
            "Exposure": 0.7,
            "WhiteBalanceAdjust": 5200,
            "WhiteBalanceTint": -2.5,
            "Contrast": 15,
            "Dehaze": 7,
        },
    )
    assert result["changed"] is True
    assert result["requires_nx_reload"] is True
    backup = Path(str(result["backup_path"]))
    assert backup.read_bytes() == original

    updated, _ = read_nx_sidecar(photo)
    assert updated["Exposure"] == 0.7
    assert updated["WhiteBalanceAdjust"] == 5200
    assert updated["WhiteBalanceTint"] == -2.5
    assert updated["Contrast"] == 15
    assert updated["Dehaze"] == 7
    assert path.read_bytes().startswith(b"\xef\xbb\xbf") is False


def test_missing_sidecar_fails_closed(tmp_path: Path) -> None:
    photo = tmp_path / "DSC_0001.NEF"
    photo.write_bytes(b"fake raw")
    try:
        write_nx_sidecar(photo, {"Exposure": 1})
    except NXSidecarError as exc:
        assert "NKSC_PARAM" in str(exc)
    else:
        raise AssertionError("missing sidecar must fail")


def test_dlighting_hs_accepts_highlight_adjustment_variant(tmp_path: Path) -> None:
    photo = tmp_path / "DSC_0001.NEF"
    photo.write_bytes(b"fake raw")
    path = _sample_sidecar(photo)
    path.write_text(
        path.read_text(encoding="utf-8").replace(
            "&lt;shadowAdjustment&gt;0&lt;/shadowAdjustment&gt;",
            "&lt;highlightAdjustment&gt;0&lt;/highlightAdjustment&gt;",
        ),
        encoding="utf-8",
    )
    params, _ = read_nx_sidecar(photo)
    assert params["DLightingHS"] == 0
    write_nx_sidecar(photo, {"DLightingHS": 25})
    params, _ = read_nx_sidecar(photo)
    assert params["DLightingHS"] == 25


def test_nx_validate_targets_and_sidecar_write(tmp_path: Path) -> None:
    photo = tmp_path / "DSC_0001.NEF"
    photo.write_bytes(b"fake raw")
    _sample_sidecar(photo)
    validated = validate_nx_targets({"Exposure": 1.25, "Contrast": 12})
    result = write_nx_sidecar(photo, validated)
    assert result["changed"] is True
    assert result["requires_nx_reload"] is True
    assert Path(str(result["backup_path"])).is_file()
    params, _ = read_nx_sidecar(photo)
    assert params["Exposure"] == 1.25
    assert params["Contrast"] == 12


def _jpg_sidecar(photo: Path, *, include_residual_exposure: bool = False) -> Path:
    """Create a realistic Nikon NX Studio JPG/RASTER .nksc without RAW Exposure/WB blocks."""
    root = Element("userData")
    _filter(root, "nikon::ColorShift")

    if include_residual_exposure:
        exposure = _filter(root, "nikon::ExposureSettings")
        _plain(exposure, "ApplyGain", "false")
        _plain(exposure, "Gain", "0")
        _plain(exposure, "SaturationAdjustment", "4")

    brightness = _filter(root, "nikon::Brightness")
    _plain(brightness, "brightness", "2")
    contrast = _filter(root, "nikon::QuickFixContrast")
    _named(contrast, "integer", "QuickFixContrast", "5")
    active = _filter(root, "nikon::ActiveDLighting")
    _named(active, "integer", "HighlightProtection", "10")
    _named(active, "integer", "ShadowProtection", "15")
    dlighting = _filter(root, "nikon::DLightingHS")
    _plain(dlighting, "shadowAdjustment", "8")
    dehaze = _filter(root, "nikon::Dehaze")
    _plain(dehaze, "level", "3")
    booster = _filter(root, "nikon::ColorBooster")
    _named(booster, "integer", "ColorBooster.active", "0")
    _named(booster, "integer", "ColorBooster.slLevel", "12")

    inner = tostring(root, encoding="unicode")
    escaped = inner.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    outer = (
        '<?xpacket begin="﻿" id="W5M0MpCehiHzreSzNTczkc9d"?>\n'
        '<x:xmpmeta xmlns:x="adobe:ns:meta/">'
        '<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
        '<rdf:Description xmlns:nine="http://ns.nikon.com/nine/1.0/">'
        f"<nine:NineEdits>{escaped}</nine:NineEdits>"
        "</rdf:Description></rdf:RDF></x:xmpmeta>"
    )
    path = sidecar_path(photo)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(outer, encoding="utf-8")
    return path


def test_jpg_sidecar_dynamic_capabilities_without_raw_blocks(tmp_path: Path) -> None:
    photo = tmp_path / "DSC_0002.JPG"
    photo.write_bytes(b"fake jpg")
    _jpg_sidecar(photo)

    read_res = read_nx_sidecar(photo)
    params, resolved_path = read_res
    assert resolved_path == sidecar_path(photo)
    assert read_res.file_format == "RASTER"
    assert "Exposure" not in params
    assert "WhiteBalanceAdjust" not in params
    assert "WhiteBalanceTint" not in params
    assert params["Brightness"] == 2
    assert params["Contrast"] == 5
    assert params["HighlightProtection"] == 10
    assert params["ShadowProtection"] == 15
    assert params["DLightingHS"] == 8
    assert params["Dehaze"] == 3
    assert params["ColorBooster"] == 12

    for raw_only in ("Exposure", "WhiteBalanceAdjust", "WhiteBalanceTint"):
        assert raw_only in read_res.unsupported_params
        assert raw_only not in read_res.available_params
    assert "Brightness" in read_res.available_params
    assert "Contrast" in read_res.available_params

    info = inspect_nx_sidecar(photo)
    assert info["file_format"] == "RASTER"
    assert info["available_params"] == list(read_res.available_params)
    assert info["unsupported_params"] == list(read_res.unsupported_params)


def test_jpg_sidecar_write_filters_raw_only_params_without_corrupting_xml(tmp_path: Path) -> None:
    photo = tmp_path / "DSC_0003.JPG"
    photo.write_bytes(b"fake jpg")
    path = _jpg_sidecar(photo)
    original = path.read_bytes()

    result = write_nx_sidecar(
        photo,
        {
            "Exposure": 0.6,
            "WhiteBalanceAdjust": 6200,
            "WhiteBalanceTint": 1.5,
            "Brightness": 14,
            "Contrast": 18,
            "HighlightProtection": 35,
            "Dehaze": 6,
        },
    )
    assert result["changed"] is True
    assert result["file_format"] == "RASTER"
    assert set(result["applied_params"]) == {
        "Brightness",
        "Contrast",
        "HighlightProtection",
        "Dehaze",
    }
    assert set(result["skipped_params"].keys()) == {
        "Exposure",
        "WhiteBalanceAdjust",
        "WhiteBalanceTint",
    }
    assert Path(str(result["backup_path"])).read_bytes() == original

    # Re-reading must succeed cleanly and preserve XML integrity.
    updated_res = read_nx_sidecar(photo)
    assert updated_res.file_format == "RASTER"
    assert updated_res.params["Brightness"] == 14
    assert updated_res.params["Contrast"] == 18
    assert updated_res.params["HighlightProtection"] == 35
    assert updated_res.params["Dehaze"] == 6
    assert "Exposure" not in updated_res.params


def test_jpg_sidecar_write_all_unsupported_params_makes_no_disk_change(tmp_path: Path) -> None:
    photo = tmp_path / "DSC_0004.JPG"
    photo.write_bytes(b"fake jpg")
    path = _jpg_sidecar(photo)
    original = path.read_bytes()

    result = write_nx_sidecar(photo, {"Exposure": 0.5, "WhiteBalanceAdjust": 6000})
    assert result["changed"] is False
    assert result["backup_path"] is None
    assert result["applied_params"] == []
    assert set(result["skipped_params"].keys()) == {"Exposure", "WhiteBalanceAdjust"}
    assert result["requires_nx_reload"] is False
    assert path.read_bytes() == original


def test_jpg_sidecar_residual_exposure_block_keeps_saturation_but_blocks_gain(
    tmp_path: Path,
) -> None:
    photo = tmp_path / "DSC_0005.JPG"
    photo.write_bytes(b"fake jpg")
    _jpg_sidecar(photo, include_residual_exposure=True)

    info = read_nx_sidecar(photo)
    assert info.file_format == "RASTER"
    assert "Exposure" not in info.available_params
    assert "Exposure" in info.unsupported_params
    assert "Saturation" in info.available_params
    assert info.params["Saturation"] == 4

    res = write_nx_sidecar(photo, {"Exposure": 0.8, "Saturation": 12})
    assert res["changed"] is True
    assert res["applied_params"] == ["Saturation"]
    assert "Exposure" in res["skipped_params"]
    re_read = read_nx_sidecar(photo)
    assert re_read.params["Saturation"] == 12
    assert "Exposure" not in re_read.params


def test_raw_sidecar_partial_filters_reports_missing_block_cleanly(tmp_path: Path) -> None:
    photo = tmp_path / "DSC_0006.NEF"
    photo.write_bytes(b"fake raw")
    path = _sample_sidecar(photo)
    # Remove nikon::Dehaze block to simulate partial filter presence on a RAW .nksc.
    content = path.read_text(encoding="utf-8")
    content = content.replace(
        '&lt;filter id="nikon::Dehaze"&gt;&lt;active&gt;false&lt;/active&gt;'
        "&lt;parameters&gt;&lt;level&gt;5&lt;/level&gt;&lt;/parameters&gt;&lt;/filter&gt;",
        "",
    )
    path.write_text(content, encoding="utf-8")

    info = read_nx_sidecar(photo)
    assert info.file_format == "RAW"
    assert "Exposure" in info.available_params
    assert "Dehaze" in info.unsupported_params
    assert "Dehaze" not in info.available_params

    res = write_nx_sidecar(photo, {"Exposure": 0.4, "Dehaze": 6})
    assert res["changed"] is True
    assert res["applied_params"] == ["Exposure"]
    assert "Dehaze" in res["skipped_params"]
    re_read = read_nx_sidecar(photo)
    assert re_read.params["Exposure"] == 0.4
    assert "Dehaze" not in re_read.params

