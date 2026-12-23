from __future__ import annotations

import base64
import struct
from pathlib import Path
from xml.etree.ElementTree import Element, SubElement, tostring

from palantir_mcp.nx_host import validate_nx_targets
from palantir_mcp.nx_sidecar import NXSidecarError, read_nx_sidecar, sidecar_path, write_nx_sidecar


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
