"""P7a offline tests: synthetic XMP only, no Lightroom, external tools or real fixtures."""

import builtins
import io
import json
import os
import socket
import subprocess
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from xml.sax.saxutils import escape, quoteattr

import pytest
from test_params import B_FREE_Y, P8_MODES, P8_RELATIVE

from palantir_mcp import params
from palantir_mcp import presets as module
from palantir_mcp.audit import AuditLog
from palantir_mcp.curves import CURVE_NAMES
from palantir_mcp.presets import Presets
from palantir_mcp.settings import Level
from palantir_mcp.writes import XmpWriter
from palantir_mcp.xmp import CRS, RDF, develop_params, read_xmp

LINEAR = [0, 0, 255, 255]
BENT = [0, 0, 128, 144, 255, 255]


def curve(name, values=LINEAR):
    points = ''.join(f'<rdf:li>{x}, {y}</rdf:li>'
                     for x, y in zip(values[::2], values[1::2], strict=True))
    return f'<c:{name}><rdf:Seq>{points}</rdf:Seq></c:{name}>'


def localized(name, entries):
    text = ''.join(f'<rdf:li xml:lang={quoteattr(lang)}>{escape(value)}</rdf:li>'
                   for lang, value in entries)
    return f'<c:{name}><rdf:Alt>{text}</rdf:Alt></c:{name}>'


def document(path, attributes=None, children=""):
    path = path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    attrs = ''.join(f' c:{key}={quoteattr(str(value))}'
                    for key, value in (attributes or {}).items())
    path.write_text(f'<rdf:RDF xmlns:rdf="{RDF}" xmlns:c="{CRS}" xmlns:other="urn:other">'
                    f'<rdf:Description rdf:about=""{attrs}>{children}'
                    '</rdf:Description></rdf:RDF>', encoding="utf-8")
    return path


@pytest.fixture
def root(tmp_path):
    return tmp_path.resolve()


@pytest.fixture
def service(settings, root):
    return Presets(replace(settings, allow_roots=(root,), exiftool=str(root / "no-exiftool")))


def raw(path):
    return develop_params(read_xmp(path, 16 * 1024 * 1024))["params"]


def tree_snapshot(root):
    return {str(p.relative_to(root)): (p.lstat().st_mode, p.lstat().st_mtime_ns,
                                      p.read_bytes() if p.is_file() else None)
            for p in [root, *root.rglob("*")]}


def test_scan_localized_names_nested_groups_order_and_summary(service, root):
    a = document(root / "a.xmp", {"Exposure2012": "+0.50", "UUID": "0010", "PresetType": "Normal"},
                 localized("Name", [("zh-CN", "中文"), ("x-default", "Zulu")])
                 + localized("Group", [("fr", "Voyage"), ("x-default", "A")])
                 + curve(CURVE_NAMES[0]))
    b = document(root / "folder" / "nested" / "Straße.XMP", {"CameraProfile": "Adobe Color"})
    c = document(root / "second.xMp", {"Contrast2012": "101"},
                 localized("Name", [("de", "alpha")]) + localized("Group", [("zh", "a")]))
    document(root / "top.xmp", children='<other:Exposure2012>4</other:Exposure2012>')
    result = service.scan(str(root))
    assert result["directory"] == str(root)
    assert result["source"] == module.SCAN_SOURCE
    assert result["recursive"] and result["max_depth"] == 4
    assert result["preset_count"] == result["total"] == result["returned"] == 4
    assert result["limit"] == 100 and result["offset"] == 0 and result["next_offset"] is None
    assert result["invalid_files"] == [] and result["invalid_count"] == 0
    assert [p["name"] for p in result["presets"]] == ["top", "alpha", "Zulu", "Straße"]
    records = {p["path"]: p for p in result["presets"]}
    assert records[str(a)] == {
        "path": str(a), "name": "Zulu", "group": "A", "uuid": "0010", "preset_type": "Normal",
        "supported_param_count": 1, "supported_curve_count": 1, "unsupported_crs_count": 0,
        "has_curves": True, "size_bytes": a.stat().st_size,
        "mtime": module.timestamp(a.stat())["mtime"], "mtime_ns": a.stat().st_mtime_ns,
    }
    assert records[str(b)]["group"] == "folder/nested"
    assert records[str(b)]["unsupported_crs_count"] == 0
    assert records[str(b)]["supported_param_count"] == 1
    assert records[str(b)]["uuid"] is records[str(b)]["preset_type"] is None
    assert records[str(c)]["supported_param_count"] == 0  # Invalid supported != bad XML.
    assert not records[str(c)]["has_curves"]


@pytest.mark.parametrize(("query", "names"), [
    ("STRASSE", ["Straße"]), ("PoRtRaIt", ["one"]), ("WINTER", ["Other"]),
    ("[one]", ["one"]), ("no-match", []), ("字" * 255, []),
])
def test_query_matches_name_group_filename_before_paging(service, root, query, names):
    document(root / "[one].xmp", {"Name": "one", "Group": "Portrait"})
    document(root / "second.xmp", {"Name": "Straße"})
    document(root / "winter.XMP", {"Name": "Other"})
    result = service.scan(str(root), query=query)
    assert [p["name"] for p in result["presets"]] == names
    assert result["preset_count"] == 3 and result["total"] == result["returned"] == len(names)
    assert result["query"] == query


@pytest.mark.parametrize(("limit", "offset", "names", "next_offset"), [
    (1, 0, ["a"], 1), (2, 1, ["B", "c"], None), (1, 2, ["c"], None),
    (500, 0, ["a", "B", "c"], None), (1, 3, [], None), (1, 10_000, [], None),
])
def test_pagination_stable_sort_and_bounds(service, root, limit, offset, names, next_offset):
    for name in ("c", "B", "a"):
        document(root / f"{name}.xmp", {"Group": "same"})
    result = service.scan(str(root), limit=limit, offset=offset)
    assert [item["name"] for item in result["presets"]] == names
    assert result["next_offset"] == next_offset and result["returned"] == len(names)
    assert result["preset_count"] == result["total"] == 3
    assert result == service.scan(str(root), limit=limit, offset=offset)


def test_sort_ties_use_full_path_and_query_pagination(service, root):
    for name in ("b", "a", "c"):
        document(root / f"{name}.xmp", {"Name": "equal", "Group": "equal"})
    document(root / "ignore.xmp", {"Name": "aaa"})
    result = service.scan(str(root), query="equal", limit=1, offset=1)
    assert result["presets"][0]["path"] == str(root / "b.xmp")
    assert result["preset_count"] == 4 and result["total"] == 3 and result["next_offset"] == 2


@pytest.mark.parametrize("kwargs", [
    {"query": value} for value in ("", " \t", "a\x00b", "x" * 256, False, 4, {}, [])
] + [{"limit": value} for value in (0, 501, -1, True, 1.0, "1", None)]
  + [{"offset": value} for value in (-1, 10001, True, 0.0, "0", None)])
def test_invalid_scan_arguments_precede_io(service, monkeypatch, kwargs):
    monkeypatch.setattr(service.policy, "directory", lambda *a: pytest.fail("unexpected IO"))
    with pytest.raises(ValueError, match="query|limit|offset"):
        service.scan("/not-accessed", **kwargs)


def test_scan_depth_four_does_not_enter_five(service, root, monkeypatch):
    folder = root
    for depth in range(6):
        document(folder / f"d{depth}.xmp")
        folder = folder / "nested"
    original = os.scandir
    visited = []

    def checked(path):
        visited.append(Path(path))
        assert len(Path(path).relative_to(root).parts) <= 4
        return original(path)

    monkeypatch.setattr(module.os, "scandir", checked)
    result = service.scan(str(root))
    assert result["preset_count"] == 5
    assert len(visited) == 5
    assert set(p["name"] for p in result["presets"]) == {f"d{i}" for i in range(5)}


def test_scan_skips_all_links_and_special_files(service, root, monkeypatch):
    good = document(root / "real.xmp")
    child = root / "child"
    child.mkdir()
    for name, target in (("file.xmp", good), ("dir", child), ("cycle", root),
                         ("broken.xmp", root / "missing"), ("other.txt", good)):
        (root / name).symlink_to(target)
    os.mkfifo(root / "pipe.xmp")
    read = Mock(wraps=module.read_xmp)
    monkeypatch.setattr(module, "read_xmp", read)
    result = service.scan(str(root))
    assert result["skipped_symlinks"] == 5 and result["returned"] == 1
    assert result["invalid_count"] == 0
    read.assert_called_once_with(good, service.settings.max_xmp_bytes)


@pytest.mark.parametrize("options", [{}, {"limit": 1}, {"query": "nothing"}, {"offset": 3}])
def test_entry_budget_is_global_and_counts_directories_non_xmp_and_links(
    service, root, monkeypatch, options,
):
    assert module.MAX_DIRECTORY_ENTRIES == 10_000
    child = root / "child"
    child.mkdir()
    (root / "a.txt").touch()
    (child / "b.txt").touch()
    (child / "link").symlink_to(root / "missing")
    monkeypatch.setattr(module, "MAX_DIRECTORY_ENTRIES", 4)
    assert service.scan(str(root), **options)["preset_count"] == 0
    (child / "fifth.txt").touch()
    with pytest.raises(ValueError, match="10000"):
        service.scan(str(root), **options)


@pytest.mark.parametrize("count", [10000, 10001, 20000])
def test_exact_ten_thousand_budget_stops_enumeration_early(service, root, monkeypatch, count):
    placeholder = root / "ordinary.txt"
    placeholder.touch()
    state = {"yielded": 0, "closed": False}

    def entries():
        for _ in range(count):
            state["yielded"] += 1
            yield SimpleNamespace(path=str(placeholder))

    @contextmanager
    def scandir(folder):
        assert folder == root
        try:
            yield entries()
        finally:
            state["closed"] = True

    monkeypatch.setattr(module.os, "scandir", scandir)
    if count == 10000:
        assert service.scan(str(root))["presets"] == []
    else:
        with pytest.raises(ValueError, match="10000"):
            service.scan(str(root))
    assert state == {"yielded": min(count, 10001), "closed": True}


def test_bad_xml_dtd_oversize_and_ambiguous_crs_are_isolated(service, root):
    document(root / "good.xmp", {"Exposure2012": "0.5"})
    document(root / "invalid-value.xmp", {"Exposure2012": "999"})
    payloads = {
        "plain.xmp": "not XML", "broken.xmp": "<broken", "not-rdf.xmp": "<x/>",
        "oversize.xmp": "x" * 4097,
        "dtd.xmp": '<!DOCTYPE x [<!ENTITY e SYSTEM "file:///must-not-read">]><x>&e;</x>',
    }
    for name, text in payloads.items():
        (root / name).write_text(text)
    document(root / "duplicate.xmp", {"Exposure2012": "1"}, '<c:Exposure2012>2</c:Exposure2012>')
    bounded = Presets(replace(service.settings, max_xmp_bytes=4096))
    result = bounded.scan(str(root))
    assert result["invalid_count"] == 6
    assert result["preset_count"] == result["total"] == 2
    errors = {Path(item["path"]).name: item["error"] for item in result["invalid_files"]}
    assert set(errors) == set(payloads) | {"duplicate.xmp"}
    assert "DTDForbidden" in errors["dtd.xmp"]
    assert "文件大小" in errors["oversize.xmp"]
    assert all(0 < len(message) <= 240 for message in errors.values())


def test_only_first_fifty_invalid_files_are_retained(service, root):
    document(root / "valid.xmp")
    for index in range(55):
        (root / f"bad-{index:03}.xmp").write_text("not xml")
    result = service.scan(str(root))
    assert result["invalid_count"] == 55 and len(result["invalid_files"]) == 50
    assert [Path(p["path"]).name for p in result["invalid_files"]] == [
        f"bad-{index:03}.xmp" for index in range(50)]
    assert result["returned"] == 1


def test_response_budget_utf8_and_exact_boundary(service, root, monkeypatch):
    document(root / "one.xmp", {"Name": "旅行"})
    baseline = service.scan(str(root))
    text = json.dumps(baseline, ensure_ascii=False)
    size = len(text.encode("utf-8"))
    assert size > len(text) and module.MAX_RESPONSE_BYTES == 2 * 1024 * 1024
    monkeypatch.setattr(module, "MAX_RESPONSE_BYTES", size)
    assert service.scan(str(root)) == baseline
    monkeypatch.setattr(module, "MAX_RESPONSE_BYTES", size - 1)
    with pytest.raises(ValueError, match="2 MiB.*limit"):
        service.scan(str(root))


def test_actual_two_mib_response_rejected_and_smaller_page_recovers(service, root):
    for index in range(5):
        document(root / f"{index}.xmp", {"Name": "界" * 150_000})
    with pytest.raises(ValueError, match="2 MiB.*limit"):
        service.scan(str(root), limit=5)
    page = service.scan(str(root), limit=1)
    assert page["returned"] == 1 and page["next_offset"] == 1 and page["total"] == 5
    assert len(json.dumps(page, ensure_ascii=False).encode("utf-8")) < 2 * 1024 * 1024


@pytest.mark.parametrize("method", ["get", "scan", "compare-preset", "compare-target"])
@pytest.mark.parametrize("kind", ["outside", "prefix", "link", "parent-link", "relative", "null"])
def test_all_entry_points_enforce_paths(service, root, method, kind):
    allowed = root / "allowed"
    allowed.mkdir()
    good = document(allowed / "good.xmp")
    outside = document(root / "allowed-prefix" / "outside.xmp")
    link = allowed / "link.xmp"
    link.symlink_to(good)
    parent_link = allowed / "alias"
    parent_link.symlink_to(good.parent, target_is_directory=True)
    values = {"outside": root, "prefix": outside.parent, "link": parent_link,
              "parent-link": parent_link / "..", "relative": "relative", "null": None}
    if method != "scan":
        values.update(outside=outside, prefix=outside, link=link,
                      **{"parent-link": parent_link / "good.xmp"})
    value = values[kind]
    value = str(value) if isinstance(value, Path) else value
    bounded = Presets(replace(service.settings, allow_roots=(allowed,)))
    with pytest.raises((ValueError, OSError)):
        if method == "scan":
            bounded.scan(value)
        elif method == "get":
            bounded.get(value)
        elif method == "compare-preset":
            bounded.compare(value, str(good))
        else:
            bounded.compare(str(good), value)


@pytest.mark.parametrize("suffix", [".jpg", ".xml", ".xmp.bak", ""])
def test_get_requires_xmp_suffix(service, root, suffix):
    path = document(root / ("preset" + suffix))
    with pytest.raises(ValueError, match="文件类型"):
        service.get(str(path))


def test_full_111_scalar_four_curve_preset_metadata_and_unsupported(service, root):
    attrs = {p.xmp or p.name: p.min for p in params.PARAMETERS}
    attrs.update(Temperature="6500", Tint="-12", Exposure2012="+0.50", UUID="000042",
                 PresetType="Normal", SupportsAmount="False", SupportsColor="True",
                 SupportsMonochrome="0", ProcessVersion="11.0", CameraProfile=" Adobe Color ",
                 ConvertToGrayscale="False", AutoLateralCA="1", LensProfileEnable="1",
                 HasSettings="True", SortName="raw", Cluster="User")
    children = localized("Name", [("fr", "voyage"), ("x-default", "  Film  ")])
    children += localized("Group", [("zh-CN", "胶片")])
    children += '<c:Look><rdf:Description c:Name="Raw Look 01"/></c:Look>'
    children += '<c:MaskGroupBasedCorrections><rdf:Seq><rdf:li c:Name="mask"/></rdf:Seq>'
    children += '</c:MaskGroupBasedCorrections>'
    children += ''.join(curve(name) for name in CURVE_NAMES)
    path = document(root / "complete.xmp", attrs, children)
    result = service.get(str(path))
    assert len(result["supported_params"]) == 114 and len(result["supported_curves"]) == 4
    assert result["supported_params"]["ConvertToGrayscale"] is False
    assert result["supported_params"]["AutoLateralCA"] == 1
    assert result["supported_params"]["LensProfileEnable"] == 1
    assert result["metadata"] == {
        "name": "  Film  ", "group": "胶片", "uuid": "000042", "preset_type": "Normal",
        "supports_amount": "False", "supports_color": "True", "supports_monochrome": "0",
        "process_version": "11.0", "camera_profile": " Adobe Color ", "look_name": "Raw Look 01",
    }
    assert result["supported_params"]["Exposure2012"] == 0.5
    assert result["supported_params"]["Temp"] == 6500
    assert result["supported_params"]["Tint"] == -12
    assert "Temperature" not in result["supported_params"]
    assert result["supported_curves"] == dict.fromkeys(CURVE_NAMES, LINEAR)
    assert result["unsupported_crs_fields"] == ["Look", "MaskGroupBasedCorrections"]
    assert len(result["invalid_supported_fields"]) == 1
    invalid = result["invalid_supported_fields"][0]
    assert invalid["name"] == "CameraProfile" and invalid["raw_value"] == " Adobe Color "
    assert invalid["reason"]
    assert {"UUID", "Name", "Group", "HasSettings", "SortName", "Cluster"} <= set(
        result["meta_fields"])
    plan = result["plan_check"]
    assert plan == params.plan_check(result["applicable_params"])
    assert plan["ok"] and plan["needs_batching"] and [len(b) for b in plan["batches"]] == [64, 54]
    assert plan["requires_human_confirmation"] and len(plan["confirmation_reasons"]) == 4
    assert len(plan["advisories"]) == 3  # GrayMixer, parametric+point, static-only; lens enabled.
    assert result["read_only"] is True and result["writes_performed"] is False
    assert result["source"] == "preset xmp file (read-only; not applied to Lightroom or any photo)"
    json.dumps(result, allow_nan=False)


def test_missing_metadata_no_numeric_or_boolean_guesses_and_meta_exclusion(service, root):
    attrs = dict.fromkeys(module.META_FIELDS - {"Name", "Group"}, "001.00")
    path = document(root / "fallback.xmp", attrs)
    result = service.get(str(path))
    assert result["metadata"]["name"] == "fallback" and result["metadata"]["group"] == ""
    assert result["metadata"]["supports_amount"] == "001.00"
    assert result["metadata"]["camera_profile"] is result["metadata"]["look_name"] is None
    assert result["meta_fields"] == sorted(attrs)
    assert result["unsupported_crs_fields"] == []
    assert (result["supported_params"] == result["supported_curves"]
            == result["applicable_params"] == {})
    empty = service.get(str(document(root / "empty.xmp")))
    assert all(value is None for key, value in empty["metadata"].items()
               if key not in {"name", "group"})


@pytest.mark.parametrize("look", [
    '<c:Look c:Name="Original"/>',
    '<c:Look><rdf:Description><c:Name>Original</c:Name></rdf:Description></c:Look>',
    '<c:Look rdf:parseType="Resource"><c:Name>Original</c:Name></c:Look>',
])
def test_look_name_preserves_structured_name_and_never_becomes_supported(service, root, look):
    result = service.get(str(document(root / "look.xmp", children=look)))
    assert result["metadata"]["look_name"] == "Original"
    assert result["unsupported_crs_fields"] == ["Look"]
    assert result["applicable_params"] == {}


@pytest.mark.parametrize("value", ["6", "-6", "0.005", "True", "false", "nan", "inf", "1e999",
                                    " 1", "1 ", "１", "1,2", "", "1 EV"])
def test_invalid_scalar_is_reported_not_clamped_or_dropped(service, root, value):
    path = document(root / "bad-value.xmp", {"Exposure2012": value, "Contrast2012": "-12"})
    result = service.get(str(path))
    assert result["supported_params"] == {"Contrast2012": -12}
    assert result["unsupported_crs_fields"] == []
    assert len(result["invalid_supported_fields"]) == 1
    item = result["invalid_supported_fields"][0]
    assert item["name"] == "Exposure2012" and item["raw_value"] == value and item["reason"]
    json.dumps(result, allow_nan=False)


@pytest.mark.parametrize(("name", "value"), [
    ("PostCropVignetteStyle", "1.5"), ("SharpenRadius", "0.55"), ("Temperature", "1999"),
    ("Tint", "151"), ("Contrast2012", "101"),
])
def test_static_ranges_steps_and_temperature_mapping(service, root, name, value):
    result = service.get(str(document(root / "invalid.xmp", {name: value})))
    assert result["supported_params"] == {}
    assert result["invalid_supported_fields"][0]["name"] == (
        "Temp" if name == "Temperature" else name)


def test_structured_scalar_is_invalid_without_flattening(service, root):
    children = '<c:Exposure2012><rdf:Seq><rdf:li>1</rdf:li></rdf:Seq></c:Exposure2012>'
    path = document(root / "structured.xmp", children=children)
    result = service.get(str(path))
    assert result["invalid_supported_fields"][0]["raw_value"] == raw(path)["Exposure2012"]
    assert result["applicable_params"] == {}


@pytest.mark.parametrize("name", CURVE_NAMES)
@pytest.mark.parametrize("body", [
    '<rdf:Seq/>', '<rdf:Bag><rdf:li>0, 0</rdf:li></rdf:Bag>',
    '<rdf:Seq><rdf:li>0, 0, 1</rdf:li></rdf:Seq>',
    '<rdf:Seq><rdf:li xml:lang="en">0, 0</rdf:li></rdf:Seq>',
    '<rdf:Seq><rdf:li>NaN, 0</rdf:li></rdf:Seq>',
    '<rdf:Seq><rdf:li>1, 1</rdf:li><rdf:li>255, 255</rdf:li></rdf:Seq>',
    '<rdf:Seq><rdf:li>0, 0</rdf:li><rdf:li>256, 255</rdf:li></rdf:Seq>',
    '<rdf:Seq><rdf:li>0, 0</rdf:li><rdf:li>0, 2</rdf:li><rdf:li>255, 255</rdf:li></rdf:Seq>',
    '<rdf:Seq><rdf:li>0, 0</rdf:li><rdf:li>64, 100</rdf:li>'
    '<rdf:li>128, 90</rdf:li><rdf:li>255, 255</rdf:li></rdf:Seq>',
])
def test_invalid_curves_use_strict_parser_and_target_policy(service, root, name, body):
    path = document(root / "curve.xmp", {"Exposure2012": "1"}, f'<c:{name}>{body}</c:{name}>')
    result = service.get(str(path))
    assert result["supported_curves"] == {}
    assert result["supported_params"] == {"Exposure2012": 1}
    item = result["invalid_supported_fields"][0]
    assert item["name"] == name and item["raw_value"] == raw(path)[name] and item["reason"]


def test_compare_all_five_scalar_states_and_precise_delta(service, root):
    preset = document(root / "preset.xmp", {
        "Exposure2012": "0.30", "Contrast2012": "10", "Highlights2012": "-12",
        "Shadows2012": "20", "Whites2012": "999", "Texture": "8", "Dehaze": "5",
        "CameraProfile": "Adobe Color"})
    target = document(root / "target.xmp", {"Exposure2012": "0.10", "Contrast2012": "10",
                     "Shadows2012": "wrong", "Whites2012": "0", "Texture": "101", "Dehaze": ".5"})
    result = service.compare(str(preset), str(target))
    changes = {item["name"]: item for item in result["changes"]}
    assert changes["Exposure2012"] == {
        "name": "Exposure2012", "label": "曝光", "group": "basic", "current": .1,
        "preset": .3, "delta": .2, "status": "changed"}
    assert changes["Contrast2012"]["status"] == "unchanged"
    assert changes["Highlights2012"]["status"] == "current_missing"
    assert changes["Highlights2012"]["current"] is changes["Highlights2012"]["delta"] is None
    for name, value in (("Shadows2012", "wrong"), ("Texture", "101"), ("Dehaze", ".5")):
        assert changes[name]["status"] == "current_invalid"
        assert changes[name]["current_raw"] == value
        assert changes[name]["current"] is changes[name]["delta"] is None
    assert changes["Whites2012"]["status"] == "preset_invalid" and changes["Whites2012"]["reason"]
    assert result["summary"] == {
        "changed_count": 1, "unchanged_count": 1, "current_missing_count": 2,
        "current_invalid_count": 3, "preset_invalid_count": 1,
        "unsupported_crs_count": 0, "applicable_count": 6}
    assert result["applicable_params"] == {
        "Exposure2012": .3, "Highlights2012": -12, "Shadows2012": 20, "Texture": 8, "Dehaze": 5,
        "CameraProfile": "Adobe Color"}
    assert changes["CameraProfile"]["status"] == "current_missing"
    assert changes["CameraProfile"]["delta"] is None
    assert result["unsupported_crs_fields"] == []
    assert result["plan_check"] == params.plan_check(result["applicable_params"], raw=raw(target))
    assert result["read_only"] is True and result["writes_performed"] is False


@pytest.mark.parametrize("name", CURVE_NAMES)
@pytest.mark.parametrize("points", [*B_FREE_Y, [0, 2, 255, 255]])
def test_free_y_presets_are_readonly_exact_targets_requiring_confirmation(
    service, root, name, points,
):
    preset = document(root / "preset.xmp", children=curve(name, points))
    target = document(root / "target.xmp", {"ToneCurveName2012": "Custom"}, curve(name))
    before = tree_snapshot(root)
    result = service.get(str(preset))
    assert result["supported_curves"] == {name: points}
    assert result["invalid_supported_fields"] == []
    result = service.compare(str(preset), str(target))
    assert result["applicable_params"] == {name: points}
    assert result["plan_check"]["ok"] and result["plan_check"]["requires_human_confirmation"]
    assert len(result["plan_check"]["confirmation_reasons"]) == 1
    assert result["read_only"] is True and result["writes_performed"] is False
    assert tree_snapshot(root) == before


@pytest.mark.parametrize("points", [BENT, [0, 2, 255, 255], [0, 24, 128, 140, 255, 255],
                                    [0, 0, 128, 100, 255, 230]])
@pytest.mark.parametrize("status", ["changed", "unchanged", "current_missing",
                                    "current_invalid", "preset_invalid"])
def test_compare_four_curve_channels_all_five_states(service, root, status, points):
    preset_curves = ''.join(curve(name, points) for name in CURVE_NAMES)
    target_curves = ''.join(curve(name, points if status == "unchanged" else LINEAR)
                            for name in CURVE_NAMES)
    if status == "current_missing":
        target_curves = ""
    elif status == "current_invalid":
        target_curves = ''.join(f'<c:{name}>not a curve</c:{name}>' for name in CURVE_NAMES)
    elif status == "preset_invalid":
        preset_curves = ''.join(curve(name, [1, 2, 255, 255]) for name in CURVE_NAMES)
    preset = document(root / "preset.xmp", children=preset_curves)
    target = document(root / "target.xmp", {"ToneCurveName2012": "Custom"}, target_curves)
    result = service.compare(str(preset), str(target))
    assert result["changes"] == []
    assert [c["name"] for c in result["curve_changes"]] == list(CURVE_NAMES)
    assert all(c["status"] == status and c["label"] for c in result["curve_changes"])
    assert result["summary"][f"{status}_count"] == 4
    applicable = status in {"changed", "current_missing", "current_invalid"}
    assert result["applicable_params"] == (dict.fromkeys(CURVE_NAMES, points) if applicable else {})
    assert result["plan_check"] == params.plan_check(result["applicable_params"], raw=raw(target))
    assert result["plan_check"]["requires_human_confirmation"] is (status == "changed")
    if status == "current_invalid":
        assert all(c["current_raw"] == "not a curve" for c in result["curve_changes"])


def test_current_historical_curve_not_repaired_by_target_policy(service, root):
    historical = [0, 12, 64, 100, 128, 50, 255, 200]
    preset = document(root / "preset.xmp", children=curve(CURVE_NAMES[0], BENT))
    target = document(root / "target.xmp", {"ToneCurveName2012": "Linear"},
                      curve(CURVE_NAMES[0], historical))
    result = service.compare(str(preset), str(target))
    item = result["curve_changes"][0]
    assert item["status"] == "changed" and item["current"] == historical
    assert result["plan_check"]["ok"] and result["plan_check"]["requires_human_confirmation"]


def test_identical_preset_empty_diff_never_adds_supporting_fields(service, root):
    preset = document(root / "same.xmp", {"Exposure2012": "0.5", "Temperature": "6000", "Tint": "0",
                      "ToneCurveName2012": "Linear", "WhiteBalance": "Auto"},
                      ''.join(curve(name) for name in CURVE_NAMES))
    result = service.compare(str(preset), str(preset))
    assert result["applicable_params"] == {}
    assert result["summary"]["unchanged_count"] == 7
    assert result["summary"]["applicable_count"] == 0
    assert result["plan_check"] == params.plan_check({}, raw=raw(preset))
    assert not result["plan_check"]["ok"] and result["plan_check"]["batches"] == []
    assert result["unsupported_crs_fields"] == ["ToneCurveName2012", "WhiteBalance"]


@pytest.mark.parametrize("incremental", ["IncrementalTemperature", "IncrementalTint"])
@pytest.mark.parametrize("temperature", ["5500", "6000", None])
def test_absolute_incremental_wb_conflict_reaches_plan_check(
    service, root, incremental, temperature,
):
    preset = document(root / "preset.xmp", {"Temperature": "6000"})
    attrs = {incremental: "0", "Tint": "10"}
    if temperature is not None:
        attrs["Temperature"] = temperature
    target = document(root / "target.xmp", attrs)
    result = service.compare(str(preset), str(target))
    assert result["applicable_params"] == {"Temp": 6000}
    assert result["changes"][0]["status"] == (
        "current_invalid" if temperature is not None else "current_missing")
    rejected = result["plan_check"]["rejected"]
    assert rejected[0]["param"] == "Temp" and "冲突" in rejected[0]["reason"]
    assert not result["plan_check"]["ok"]


@pytest.mark.parametrize(("targets", "current"), [
    ({"Temperature": "6000"}, {"Temperature": "5500"}),
    ({"Temperature": "6000"}, {"Temperature": "5500", "Tint": "invalid"}),
    ({"Tint": "10"}, {"Tint": "0"}),
    ({"Tint": "10"}, {"Tint": "0", "Temperature": "1999"}),
])
def test_incomplete_or_invalid_absolute_wb_pair_is_not_authorized(service, root, targets, current):
    preset = document(root / "preset.xmp", targets)
    target = document(root / "target.xmp", current)
    result = service.compare(str(preset), str(target))
    assert result["changes"][0]["status"] == "current_invalid"
    assert result["summary"]["applicable_count"] == 1
    assert not result["plan_check"]["ok"]
    assert "白平衡" in result["plan_check"]["rejected"][0]["reason"]


@pytest.mark.parametrize("curve_name", [None, "", "   "])
def test_changed_curve_requires_readable_current_curve_name(service, root, curve_name):
    preset = document(root / "preset.xmp", children=curve(CURVE_NAMES[0], BENT))
    attrs = {} if curve_name is None else {"ToneCurveName2012": curve_name}
    target = document(root / "target.xmp", attrs, curve(CURVE_NAMES[0]))
    result = service.compare(str(preset), str(target))
    assert result["curve_changes"][0]["status"] == "changed"
    assert result["applicable_params"] == {CURVE_NAMES[0]: BENT}
    assert not result["plan_check"]["ok"]
    assert "ToneCurveName2012" in result["plan_check"]["rejected"][0]["reason"]


@pytest.mark.parametrize("level", list(Level))
def test_zero_disk_writes_processes_network_and_audit_for_all_operations(
    service, root, monkeypatch, level,
):
    preset = document(root / "preset.xmp", {"Exposure2012": "1"})
    target = document(root / "target.xmp", {"Exposure2012": "0"})
    broken = root / "broken.xmp"
    broken.write_text("not xml")
    before = tree_snapshot(root)
    service = Presets(replace(service.settings, level=level))

    def forbidden(*args, **kwargs):
        pytest.fail("read-only preset operation attempted a write/process/network")

    with monkeypatch.context() as guard:
        for owner, names in ((os, ("write", "mkdir", "unlink", "replace", "rename", "remove")),
                             (subprocess, ("run", "Popen")), (socket, ("create_connection",))):
            for name in names:
                guard.setattr(owner, name, forbidden)
        for owner in (builtins, io):
            original = owner.open

            def read_only(file, mode="r", *args, _original=original, **kwargs):
                if any(flag in mode for flag in "wax+"):
                    forbidden()
                return _original(file, mode, *args, **kwargs)

            guard.setattr(owner, "open", read_only)
        assert service.scan(str(root))["invalid_count"] == 1
        assert service.get(str(preset))["read_only"]
        assert service.compare(str(preset), str(target))["read_only"]
        with pytest.raises(ValueError):
            service.scan(str(root), limit=0)
        with pytest.raises(Exception, match="syntax error"):
            service.get(str(broken))
    assert tree_snapshot(root) == before


@pytest.mark.parametrize("form", ["attribute", "element"])
def test_p8_six_fields_decode_typed_targets_and_roundtrip_to_writer(service, root, form):
    expected = {"IncrementalTemperature": -100, "IncrementalTint": 100,
                "ConvertToGrayscale": True, "LensProfileEnable": 1, "AutoLateralCA": 1,
                "CameraProfile": '胶片 & <Camera> "A"'}
    attrs = expected if form == "attribute" else {}
    children = "" if form == "attribute" else ''.join(
        f'<c:{key}>{escape(str(value))}</c:{key}>' for key, value in expected.items())
    preset = document(root / "preset.xmp", attrs, children)
    result = service.get(str(preset))
    assert result["supported_params"] == result["applicable_params"] == expected
    assert all(type(result["supported_params"][key]) is type(value)
               for key, value in expected.items())
    assert result["invalid_supported_fields"] == result["unsupported_crs_fields"] == []
    assert result["supported_curves"] == {}
    assert result["plan_check"] == params.plan_check(expected)
    assert result["plan_check"]["ok"]
    initial = {"IncrementalTemperature": 0, "IncrementalTint": 0,
               "ConvertToGrayscale": False, "LensProfileEnable": 0, "AutoLateralCA": 0,
               "CameraProfile": "Adobe Color", "WhiteBalance": "As Shot"}
    target = document(root / "target.xmp", initial)
    original, preset_bytes = target.read_bytes(), preset.read_bytes()
    compared = service.compare(str(preset), str(target))
    assert compared["plan_check"]["ok"] and compared["summary"]["changed_count"] == 6
    assert compared["applicable_params"] == expected
    changes = {item["name"]: item for item in compared["changes"]}
    for key in ("ConvertToGrayscale", "LensProfileEnable", "AutoLateralCA", "CameraProfile"):
        assert changes[key]["delta"] is None
    assert changes["IncrementalTemperature"]["delta"] == -100
    assert changes["IncrementalTint"]["delta"] == 100
    config = replace(service.settings, level=Level.PATCH)
    writer = XmpWriter(config, AuditLog(config.log_dir))
    receipt = writer.patch(str(target), compared["applicable_params"])
    assert params.current_params(raw(target)) == expected
    assert raw(target)["WhiteBalance"] == "Custom"
    again = service.compare(str(preset), str(target))
    assert again["summary"]["unchanged_count"] == 6 and again["applicable_params"] == {}
    writer.restore(str(target), receipt["backup_path"])
    assert target.read_bytes() == original and preset.read_bytes() == preset_bytes


@pytest.mark.parametrize("name", P8_RELATIVE)
@pytest.mark.parametrize("value,expected", [("-100", -100), ("100", 100), ("+01", 1),
                                           ("1.0", 1), ("1e1", 10), ("-0.00", 0)])
def test_p8_relative_preset_xmp_numbers_become_strict_integer_targets(service, root,
                                                                   name, value, expected):
    preset = document(root / "preset.xmp", {name: value})
    result = service.get(str(preset))
    assert result["supported_params"] == {name: expected}
    assert type(result["supported_params"][name]) is int
    assert result["plan_check"]["ok"]
    assert "WhiteBalance=Custom" in " ".join(result["plan_check"]["advisories"])
    assert result["plan_check"]["valid"][0]["kind"] == "relative_wb"


P8_BAD_PRESET_VALUES = [
    ("ConvertToGrayscale", text) for text in ("true", "false", "TRUE", "0", "1", " True", "False ")
] + [(name, text) for name in ("LensProfileEnable", "AutoLateralCA")
     for text in ("True", "False", "-1", "2", "1.0", "+1", "01", "1e0", " 1", "1 ", "１")]
P8_BAD_PRESET_VALUES += [(name, text) for name in P8_RELATIVE
                        for text in ("-101", "101", "1.5", "NaN", "Inf", "1e999", " 1", "１",
                                     "1.000000000000000000001", "100.00000000000000001",
                                     "-100.00000000000000001", "1e-9999",
                                     "1e999999999999999999999999999")]

P8_BAD_PRESET_VALUES += [("CameraProfile", text) for text in
                        ("", " ", " Adobe Color", "Adobe Color ", "x" * 201,
                         "a\x7fb", "a\nb", "a\tb", "a\rb")]


@pytest.mark.parametrize("name,text", P8_BAD_PRESET_VALUES)
@pytest.mark.parametrize("form", ["attribute", "element"])
def test_p8_invalid_supported_preset_values_reported_verbatim(service, root, name, text, form):
    child = f'<c:{name}>{escape(text).replace(chr(13), "&#13;")}</c:{name}>'
    preset = document(root / "bad.xmp", {"Exposure2012": "1", **(
        {name: text} if form == "attribute" else {})}, child if form == "element" else "")
    result = service.get(str(preset))
    assert result["supported_params"] == {"Exposure2012": 1}
    assert result["unsupported_crs_fields"] == []
    assert len(result["invalid_supported_fields"]) == 1
    item = result["invalid_supported_fields"][0]
    assert item["name"] == name and item["raw_value"] == text and item["reason"]
    target = document(root / "target.xmp", {name: text})
    compared = service.compare(str(preset), str(target))
    assert next(item for item in compared["changes"] if item["name"] == name)["status"] == (
        "preset_invalid")
    assert name not in compared["applicable_params"]
    json.dumps(result, allow_nan=False)


@pytest.mark.parametrize("name", [row[0] for row in P8_MODES] + list(P8_RELATIVE))
def test_p8_structured_preset_field_invalid_not_flattened(service, root, name):
    preset = document(root / "structured.xmp", children=
                      f'<c:{name}><rdf:Seq><rdf:li>1</rdf:li></rdf:Seq></c:{name}>')
    result = service.get(str(preset))
    assert result["supported_params"] == result["applicable_params"] == {}
    assert result["unsupported_crs_fields"] == []
    assert result["invalid_supported_fields"][0]["raw_value"] == raw(preset)[name]


@pytest.mark.parametrize("absolute", ["Temperature", "Tint"])
@pytest.mark.parametrize("relative", P8_RELATIVE)
@pytest.mark.parametrize("value", ["0", "invalid"])
def test_p8_preset_mixed_wb_rejected_by_presence_before_invalid_fields_are_dropped(
    service, root, absolute, relative, value,
):
    preset = document(root / "mixed.xmp", {absolute: "6000" if absolute == "Temperature" else "0",
                      relative: value, "Exposure2012": "1"})
    result = service.get(str(preset))
    assert result["applicable_params"] == {"Exposure2012": 1}
    assert {item["name"] for item in result["invalid_supported_fields"]} == {
        "Temp" if absolute == "Temperature" else "Tint", relative}
    assert all("互斥冲突" in item["reason"] for item in result["invalid_supported_fields"])
    assert result["unsupported_crs_fields"] == []


@pytest.mark.parametrize("name,kind,group,old,new", P8_MODES)
@pytest.mark.parametrize("status", ["changed", "unchanged", "current_missing", "current_invalid"])
def test_p8_preset_mode_compare_types_and_no_arithmetic(service, root, name, kind, group,
                                                       old, new, status):
    preset = document(root / "preset.xmp", {name: new})
    attributes = {} if status == "current_missing" else {name: (
        new if status == "unchanged" else " " if status == "current_invalid" else old)}
    target = document(root / "target.xmp", attributes)
    compared = service.compare(str(preset), str(target))
    item = compared["changes"][0]
    assert item["status"] == status and item["delta"] is None
    assert item["preset"] == new and type(item["preset"]) is type(new)
    if status in {"changed", "unchanged"}:
        assert type(item["current"]) is type(old)
    assert compared["plan_check"]["ok"] is (status == "changed")
    assert compared["applicable_params"] == ({} if status == "unchanged" else {name: new})


@pytest.mark.parametrize("name", P8_RELATIVE)
@pytest.mark.parametrize("case", ["fractional", "missing-companion", "bad-companion", "mixed"])
def test_p8_preset_relative_current_contract_matches_write_validator(service, root, name, case):
    companion = next(key for key in P8_RELATIVE if key != name)
    preset = document(root / "preset.xmp", {name: 10})
    attributes = {name: "1.5", companion: "-2.5"}
    if case == "missing-companion":
        del attributes[companion]
    elif case == "bad-companion":
        attributes[companion] = "101"
    elif case == "mixed":
        attributes["Tint"] = "0"
    target = document(root / "target.xmp", attributes)
    result = service.compare(str(preset), str(target))
    assert result["changes"][0]["status"] == (
        "changed" if case == "fractional" else "current_invalid")
    assert result["plan_check"] == params.plan_check({name: 10}, raw(target))
    assert result["plan_check"]["ok"] is (case == "fractional")
    if case == "fractional":
        assert result["changes"][0]["delta"] == 8.5
        assert params.validate_targets(result["applicable_params"], raw(target)) == {
            name: 10, companion: -2.5, "WhiteBalance": "Custom"}
    else:
        with pytest.raises(ValueError):
            params.validate_targets(result["applicable_params"], raw(target))


def test_p8_remaining_rendering_and_support_fields_stay_unsupported(service, root):
    names = ("Look", "WhiteBalance", "ToneCurveName2012", "PointColors", "ColorVariance",
             "LensProfileSetup", "LensProfileName")
    preset = document(root / "unsupported.xmp", dict.fromkeys(names, "opaque"))
    result = service.get(str(preset))
    assert result["unsupported_crs_fields"] == sorted(names)
    assert result["supported_params"] == result["applicable_params"] == {}
    assert result["invalid_supported_fields"] == []
    for name in names:
        assert not params.plan_check({name: "opaque"})["ok"]
        with pytest.raises(ValueError):
            params.validate_targets({name: "opaque"}, {name: "opaque"})


def test_p8_scan_counts_all_six_fields_and_keeps_read_only_contract(service, root):
    fields = {**dict.fromkeys(P8_RELATIVE, 0), **{row[0]: row[4] for row in P8_MODES}}
    preset = document(root / "six.xmp", fields)
    before = tree_snapshot(root)
    result = service.scan(str(root))
    assert result["presets"][0]["supported_param_count"] == 6
    assert result["presets"][0]["unsupported_crs_count"] == 0
    assert service.get(str(preset))["read_only"] is True
    assert service.compare(str(preset), str(preset))["writes_performed"] is False
    assert tree_snapshot(root) == before
