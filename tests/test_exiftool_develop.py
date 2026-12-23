"""Offline D4 checks: synthetic XMP only, no Lightroom, catalog or photo fixtures."""

import json
import os
import subprocess
from pathlib import Path
from unittest.mock import Mock
from xml.etree import ElementTree as ET

import pytest
from test_params import (
    A_NAMES,
    A_RANGES,
    B_LINEAR,
    B_NAMES,
    B_TARGET,
    C_NAMES,
    C_RANGES,
    EXCLUDED_NAMES,
    b_curve_xml,
)
from test_xmp import document

from palantir_mcp import exiftool as exiftool_module
from palantir_mcp.curves import scope_equal, xmp_curve
from palantir_mcp.exiftool import ExifTool
from palantir_mcp.params import PARAMETERS, current_params
from palantir_mcp.xmp import CRS, RDF, develop_params, read_xmp

# Independent expected vocabulary/order, not derived from the implementation.
XMP_VALUES = {
    "Exposure2012": 0.25,
    "Contrast2012": -12,
    "Highlights2012": -23,
    "Shadows2012": 24,
    "Whites2012": 15,
    "Blacks2012": -16,
    "Clarity2012": 17,
    "Sharpness": 40,
    "Temperature": 5500,
    "Tint": 10,
    "Vibrance": 18,
    "Saturation": -19,
    "Texture": 20,
    "WhiteBalance": "Custom",
    "ProcessVersion": "15.4",
    "IncrementalTemperature": 0,
    "IncrementalTint": -2,
}
EXIFTOOL_NAMES = (
    *("ColorTemperature" if key == "Temperature" else key for key in tuple(XMP_VALUES)[:13]),
    *A_NAMES, *C_NAMES,
    "WhiteBalance", "ProcessVersion", "IncrementalTemperature", "IncrementalTint",
    *B_NAMES, "ToneCurveName2012",
)
NUMERIC_NAMES = tuple(name for name in EXIFTOOL_NAMES if name not in (
    "WhiteBalance", "ProcessVersion", "ToneCurveName2012", *B_NAMES,
))


@pytest.fixture
def engine():
    return ExifTool("/unused/exiftool", 1)


@pytest.fixture
def mock_output(monkeypatch, engine):
    def install(payload):
        run = Mock(return_value=payload)
        monkeypatch.setattr(engine, "_run", run)
        return run

    return install


def encoded(fields):
    return json.dumps([fields]).encode("utf-8")


def fields_for(values):
    return {
        "XMP-crs:" + ("ColorTemperature" if key == "Temperature" else key): value
        for key, value in values.items()
    }


@pytest.fixture
def mock_process(monkeypatch):
    """Exercise the actual bounded runner using mock Popen and local pipe bytes."""
    streams = []

    def install(payload=b"[{}]", stderr=b"", returncode=0):
        def pipe(data):
            reader, writer = os.pipe()
            stream = os.fdopen(reader, "rb")
            streams.append(stream)
            try:
                os.write(writer, data)
            finally:
                os.close(writer)
            return stream

        process = Mock(stdout=pipe(payload), stderr=pipe(stderr))
        process.wait.return_value = returncode
        process.poll.return_value = returncode
        popen = Mock(return_value=process)
        monkeypatch.setattr(exiftool_module.subprocess, "Popen", popen)
        return popen, process

    yield install
    for stream in streams:
        stream.close()


def test_fixed_command_and_original_crs_names(engine, mock_process, tmp_path):
    path = tmp_path / "-overwrite_original ; $(false) 色温.XMP"
    values = XMP_VALUES | {name: high for name, _, high, _ in (*A_RANGES, *C_RANGES)}
    fields = {"SourceFile": str(path), **fields_for(values)}
    popen, process = mock_process(encoded(fields))
    assert engine.develop(path) == values
    expected_scalars = (set(XMP_VALUES) | set(A_NAMES) | set(C_NAMES)) - {
        "WhiteBalance", "ProcessVersion", "IncrementalTemperature", "IncrementalTint",
    }
    assert len(expected_scalars) == len(PARAMETERS) == 111
    assert len(C_NAMES) == len(set(C_NAMES)) == 53
    assert {p.xmp or p.name for p in PARAMETERS} == expected_scalars
    assert len(EXIFTOOL_NAMES) == len(set(EXIFTOOL_NAMES)) == 120
    assert len(NUMERIC_NAMES) == 113
    popen.assert_called_once_with(
        [engine.executable, "-config", "", "-j", "-n", "-G1",
         *[f"-XMP-crs:{name}" for name in EXIFTOOL_NAMES], str(path)],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    assert process.stdout.closed and process.stderr.closed
    process.kill.assert_not_called()


def test_no_caller_flags(engine, mock_output):
    run = mock_output(b"[{}]")
    with pytest.raises(TypeError):
        engine.develop(Path("/sample.xmp"), flags=["-overwrite_original"])
    with pytest.raises(TypeError):
        engine.develop(Path("/sample.xmp"), ["-overwrite_original"])
    run.assert_not_called()


@pytest.mark.parametrize("path", [
    Path("sample.xmp"), Path("../sample.xmp"), Path("-config.xmp"),
    Path("/sample.jpg"), Path("/sample.nef"), Path("/sample.lrcat"),
    Path("/sample.xmp.bak"), Path("/sample"), "/sample.xmp", None,
])
def test_reject_paths_before_running(engine, mock_output, path):
    run = mock_output(b"[{}]")
    with pytest.raises(ValueError, match="绝对 .xmp"):
        engine.develop(path)
    run.assert_not_called()


def test_reject_directory_before_running(engine, mock_output, tmp_path):
    path = tmp_path / "directory.xmp"
    path.mkdir()
    run = mock_output(b"[{}]")
    with pytest.raises(ValueError, match="绝对 .xmp"):
        engine.develop(path)
    run.assert_not_called()


@pytest.mark.parametrize("fields", [{}, {"SourceFile": "/sample.xmp"}])
def test_missing_fields_have_no_defaults(engine, mock_output, fields):
    mock_output(encoded(fields))
    assert engine.develop(Path("/sample.xmp")) == {}


@pytest.mark.parametrize("payload", [
    b"", b"not JSON", b"[{", b"[{},]", b"[{}] trailing", b"[{}][{}]",
    b'[{"XMP-crs:Tint": "\xff"}]', b'[{"XMP-crs:Tint": 01}]',
    b'[{"XMP-crs:Tint": +1}]', b'[{"XMP-crs:Tint": 1,}]',
    "[{}]".encode("utf-16"),
])
def test_malformed_json_is_rejected(engine, mock_output, payload):
    mock_output(payload)
    with pytest.raises(ValueError, match="JSON"):
        engine.develop(Path("/sample.xmp"))


def test_deeply_nested_json_is_rejected(engine, mock_output):
    # Some Python versions parse this depth; others raise RecursionError first.
    mock_output(b'[{"XMP-crs:Tint":' + b"[" * 2000 + b"0" + b"]" * 2000 + b"}]")
    with pytest.raises(ValueError):
        engine.develop(Path("/sample.xmp"))


@pytest.mark.parametrize("payload", [
    b"{}", b"null", b"true", b"1", b'"x"', b"[]", b"[{},{}]", b"[null]",
    b"[false]", b"[1]", b'["x"]', b"[[]]", b'{"0": {}}',
])
def test_only_one_object_in_array_is_accepted(engine, mock_output, payload):
    mock_output(payload)
    with pytest.raises(ValueError, match="非单文件"):
        engine.develop(Path("/sample.xmp"))


@pytest.mark.parametrize("key", [
    "Error", "Warning", "ExifTool:Error", "ExifTool:Warning", "XMP-crs:Warning",
])
@pytest.mark.parametrize("value", ["diagnostic", "", None, False, 0])
def test_error_and_warning_presence_rejects_all_results(engine, mock_output, key, value):
    mock_output(encoded({"XMP-crs:Tint": 10, key: value}))
    with pytest.raises(ValueError, match="Error/Warning"):
        engine.develop(Path("/sample.xmp"))


@pytest.mark.parametrize("payload", [
    b'[{"XMP-crs:Tint":1,"XMP-crs:Tint":1}]',
    b'[{"XMP-crs:Tint":1,"XMP-crs:Tint":2}]',
    b'[{"XMP-crs:Tint":1,"XMP-crs:T\\u0069nt":2}]',
    b'[{"SourceFile":"/sample.xmp","SourceFile":"/sample.xmp"}]',
    b'[{"XMP-crs:Tint":{"a":1,"a":2}}]',
])
def test_duplicate_keys_are_not_silently_overwritten(engine, mock_output, payload):
    mock_output(payload)
    with pytest.raises(ValueError, match="重复 key"):
        engine.develop(Path("/sample.xmp"))


@pytest.mark.parametrize("key", [
    "XMP-crs:Temp", "XMP-crs:Temperature", "XMP-crs:Unknown", "XMP-crs:Exposure",
    "XMP-crs:ToneCurvePV2013", "XMP-crs:Tint:extra", "XMP-crs:",
    "Tint", "XMP:Tint", "XMP-CRS:Tint", "XMP-exif:WhiteBalance", "File:FileType",
])
def test_unrequested_fields_are_rejected_not_merged(engine, mock_output, key):
    mock_output(encoded({"XMP-crs:Tint": 10, key: 20}))
    with pytest.raises(ValueError, match="未请求"):
        engine.develop(Path("/sample.xmp"))


@pytest.mark.parametrize("value", ["/other.xmp", 1, True, None, [], {}])
def test_source_file_must_match_request(engine, mock_output, value):
    mock_output(encoded({"SourceFile": value, "XMP-crs:Tint": 10}))
    with pytest.raises(ValueError, match="SourceFile"):
        engine.develop(Path("/sample.xmp"))


@pytest.mark.parametrize("name", EXIFTOOL_NAMES)
@pytest.mark.parametrize("value", [
    True, False, None, [], [1], {}, {"value": 1},
    float("nan"), float("inf"), -float("inf"), 10**400,
])
def test_every_field_rejects_nonfinite_boolean_null_and_nested_values(
    engine, mock_output, name, value,
):
    mock_output(encoded({f"XMP-crs:{name}": value}))
    with pytest.raises(ValueError):
        engine.develop(Path("/sample.xmp"))


@pytest.mark.parametrize("literal", ["1e999", "-1e999", "NaN", "Infinity", "-Infinity"])
def test_json_numeric_overflow_and_extensions_fail_closed(engine, mock_output, literal):
    mock_output(f'[{{"XMP-crs:Tint":{literal}}}]'.encode())
    with pytest.raises(ValueError):
        engine.develop(Path("/sample.xmp"))


@pytest.mark.parametrize("name", NUMERIC_NAMES)
@pytest.mark.parametrize("value", [0, -0.0, -12, 0.25, "0", "-0.00", "+001.25", ".5", "1.", "1E+2"])
def test_numeric_scalars_are_validated_without_coercion(engine, mock_output, name, value):
    mock_output(encoded({f"XMP-crs:{name}": value}))
    result = engine.develop(Path("/sample.xmp"))
    original = "Temperature" if name == "ColorTemperature" else name
    assert result == {original: value}
    assert type(result[original]) is type(value)


@pytest.mark.parametrize("value", [
    "", " ", "NaN", "Inf", "+Infinity", "-inf", "1e999", "-1e999",
    " 1", "1 ", "1\n", "1\t", "1\x00", "1_000", "1,000", "0x10",
    "１", "١", "1 EV", "true", ".", "+", "1e", "1/2", "--1",
])
@pytest.mark.parametrize("name", NUMERIC_NAMES)
def test_numeric_string_grammar_is_explicit(engine, mock_output, value, name):
    mock_output(encoded({f"XMP-crs:{name}": value}))
    with pytest.raises(ValueError, match="有限标量"):
        engine.develop(Path("/sample.xmp"))


@pytest.mark.parametrize("mode", ["Custom", "As Shot", "Auto", "Daylight"])
def test_white_balance_remains_text_with_numeric_output(engine, mock_output, mode):
    mock_output(encoded({"XMP-crs:WhiteBalance": mode}))
    assert engine.develop(Path("/sample.xmp")) == {"WhiteBalance": mode}


@pytest.mark.parametrize("value", ["", " ", 0, 1, 1.5])
def test_white_balance_requires_nonempty_text(engine, mock_output, value):
    mock_output(encoded({"XMP-crs:WhiteBalance": value}))
    with pytest.raises(ValueError):
        engine.develop(Path("/sample.xmp"))


@pytest.mark.parametrize("value", ["15.4", "15.4.1", "11.0", 15.4, 11])
def test_process_version_is_not_guessed_or_coerced(engine, mock_output, value):
    mock_output(encoded({"XMP-crs:ProcessVersion": value}))
    actual = engine.develop(Path("/sample.xmp"))["ProcessVersion"]
    assert actual == value and type(actual) is type(value)


@pytest.mark.parametrize("value", ["", " ", "\n"])
def test_empty_process_version_is_rejected(engine, mock_output, value):
    mock_output(encoded({"XMP-crs:ProcessVersion": value}))
    with pytest.raises(ValueError):
        engine.develop(Path("/sample.xmp"))


@pytest.mark.parametrize("field", ["IncrementalTemperature", "IncrementalTint"])
def test_incremental_zero_is_preserved_for_unsafe_wb_detection(engine, mock_output, field):
    values = {"Temperature": 5500, "Tint": 10, "Exposure2012": 0.25, field: 0}
    mock_output(encoded(fields_for(values)))
    actual = engine.develop(Path("/sample.xmp"))
    assert actual == values
    assert current_params(actual) == {"Exposure2012": 0.25}


def test_no_range_step_filtering_or_missing_companion_synthesis(engine, mock_output):
    values = {"Temperature": 1, "Exposure2012": 9.001}
    mock_output(encoded(fields_for(values)))
    assert engine.develop(Path("/sample.xmp")) == values


@pytest.mark.parametrize(
    "stderr", [b"Warning: incomplete XMP\n", b"Error: invalid XMP\n", b"other"],
)
def test_even_zero_exit_stderr_fails_closed(engine, mock_process, stderr):
    _, process = mock_process(encoded({"XMP-crs:Tint": 10}), stderr=stderr)
    with pytest.raises(ValueError, match="stderr"):
        engine.develop(Path("/sample.xmp"))
    assert process.stdout.closed and process.stderr.closed


def test_existing_runner_keeps_default_stderr_behavior(engine, mock_process):
    mock_process(b"13.55\n", stderr=b"existing diagnostic")
    assert engine.version() == "13.55"


def test_nonzero_exit_does_not_accept_partial_json(engine, mock_process):
    _, process = mock_process(encoded({"XMP-crs:Tint": 10}), returncode=1)
    with pytest.raises(RuntimeError, match="exit=1"):
        engine.develop(Path("/sample.xmp"))
    assert process.stdout.closed and process.stderr.closed


def test_missing_executable(engine, monkeypatch):
    monkeypatch.setattr(exiftool_module.subprocess, "Popen", Mock(side_effect=FileNotFoundError))
    with pytest.raises(RuntimeError, match="找不到 ExifTool"):
        engine.develop(Path("/sample.xmp"))


def test_deadline_timeout_kills_and_reaps_process(engine, mock_process, monkeypatch):
    _, process = mock_process()
    process.poll.return_value = None
    monkeypatch.setattr(exiftool_module, "monotonic", Mock(side_effect=[0, 2]))
    with pytest.raises(RuntimeError, match="超时"):
        engine.develop(Path("/sample.xmp"))
    process.kill.assert_called_once_with()
    process.wait.assert_called_once_with()
    assert process.stdout.closed and process.stderr.closed


def test_wait_timeout_kills_and_reaps_process(engine, mock_process):
    _, process = mock_process()
    process.poll.return_value = None
    process.wait.side_effect = [subprocess.TimeoutExpired("exiftool", 1), 0]
    with pytest.raises(RuntimeError, match="超时"):
        engine.develop(Path("/sample.xmp"))
    process.kill.assert_called_once_with()
    assert process.wait.call_count == 2
    assert process.stdout.closed and process.stderr.closed


@pytest.fixture
def real_engine(settings):
    # No local_fixtures: that fixture depends on the user's real photo library.
    assert Path(settings.exiftool).is_file(), "需要已有本地 ExifTool；设置 PALANTIR_EXIFTOOL"
    return ExifTool(settings.exiftool, 10)


def write_xmp(path, values, form="attribute"):
    root = ET.Element("{adobe:ns:meta/}xmpmeta")
    rdf = ET.SubElement(root, f"{{{RDF}}}RDF")
    description = ET.SubElement(rdf, f"{{{RDF}}}Description", {f"{{{RDF}}}about": ""})
    for key, value in values.items():
        if form == "attribute":
            description.set(f"{{{CRS}}}{key}", str(value))
        else:
            ET.SubElement(description, f"{{{CRS}}}{key}").text = str(value)
    # Unrequested CRS and other namespaces must never leak through tag selection.
    description.set(f"{{{CRS}}}Exposure", "4")
    description.set("{http://ns.adobe.com/exif/1.0/}WhiteBalance", "1")
    path.write_bytes(ET.tostring(root, encoding="utf-8", xml_declaration=True))
    return path


@pytest.mark.integration
@pytest.mark.parametrize("form", ["attribute", "element"])
def test_real_exiftool_matches_independent_xmp_reader_without_mutation(real_engine, tmp_path, form):
    path = write_xmp(tmp_path / "-参数 ; $(false).xmp", XMP_VALUES, form)
    before, stat = path.read_bytes(), path.stat()
    actual = real_engine.develop(path)
    raw = develop_params(read_xmp(path, 16 * 1024 * 1024))["params"]
    assert set(actual) == set(XMP_VALUES)
    for name, expected in XMP_VALUES.items():
        if name == "WhiteBalance":
            assert actual[name] == raw[name] == expected == "Custom"
        elif name == "ProcessVersion":
            assert str(actual[name]) == raw[name] == expected
        else:
            assert float(actual[name]) == float(raw[name]) == expected
    assert "Temp" not in actual and "ColorTemperature" not in actual
    assert "Temp" not in current_params(actual) and "Tint" not in current_params(actual)
    assert path.read_bytes() == before
    assert (path.stat().st_ino, path.stat().st_mtime_ns) == (stat.st_ino, stat.st_mtime_ns)
    assert set(tmp_path.iterdir()) == {path}


@pytest.mark.integration
@pytest.mark.parametrize("values", [{}, {"Exposure2012": 0.75}, {"Temperature": 6500}])
def test_real_missing_fields_do_not_gain_defaults(real_engine, tmp_path, values):
    path = write_xmp(tmp_path / "minimal.xmp", values)
    assert real_engine.develop(path) == values


@pytest.mark.integration
def test_real_malformed_xmp_fails_closed_without_mutation(real_engine, tmp_path):
    path = tmp_path / "broken.xmp"
    path.write_bytes(b'<x:xmpmeta xmlns:x="adobe:ns:meta/"><broken>')
    before = path.read_bytes()
    with pytest.raises((ValueError, RuntimeError)):
        real_engine.develop(path)
    assert path.read_bytes() == before


@pytest.mark.integration
@pytest.mark.parametrize("form", ["attribute", "element"])
@pytest.mark.parametrize("bound", [1, 2], ids=["minimum", "maximum"])
def test_real_a_45_fields_match_oracle_without_defaults(real_engine, tmp_path, form, bound):
    values = {row[0]: row[bound] for row in A_RANGES}
    path = write_xmp(tmp_path / "a-batch.xmp", values, form)
    before = path.read_bytes()
    actual = real_engine.develop(path)
    assert len(actual) == 45
    assert actual == values
    assert current_params(actual) == values
    assert path.read_bytes() == before


@pytest.mark.integration
@pytest.mark.parametrize("form", ["attribute", "element"])
@pytest.mark.parametrize("bound", [1, 2], ids=["minimum", "maximum"])
def test_real_c_53_fields_match_oracle_without_defaults(real_engine, tmp_path, form, bound):
    values = {row[0]: row[bound] for row in C_RANGES}
    path = write_xmp(tmp_path / "c-batch.xmp", values, form)
    before, stat = path.read_bytes(), path.stat()
    actual = real_engine.develop(path)
    raw = develop_params(read_xmp(path, 16 * 1024 * 1024))["params"]
    assert len(actual) == 53
    assert actual == values == {name: float(raw[name]) for name in C_NAMES}
    assert current_params(actual) == values
    assert path.read_bytes() == before
    assert (path.stat().st_ino, path.stat().st_mtime_ns) == (stat.st_ino, stat.st_mtime_ns)
    assert set(tmp_path.iterdir()) == {path}


@pytest.mark.parametrize("name", (*A_NAMES, *C_NAMES))
def test_each_missing_a_c_exiftool_field_is_not_synthesized(engine, mock_output, name):
    values = dict.fromkeys((*A_NAMES, *C_NAMES), 1)
    del values[name]
    mock_output(encoded(fields_for(values)))
    assert engine.develop(Path("/sample.xmp")) == values


@pytest.mark.parametrize("name", EXCLUDED_NAMES[2:])
def test_a_excluded_colorgrade_and_crop_tags_remain_unrequested(engine, mock_output, name):
    mock_output(encoded({"XMP-crs:Dehaze": 1, f"XMP-crs:{name}": 0}))
    with pytest.raises(ValueError, match="未请求"):
        engine.develop(Path("/sample.xmp"))


@pytest.mark.parametrize("name", B_NAMES)
def test_b_exiftool_point_strings_decode_to_flat_without_other_channels(engine, mock_output, name):
    mock_output(encoded({f"XMP-crs:{name}": [
        " +0, 0.0 ", "32.5, 12.25", "128, 1.6e2", "255, 255"]}))
    assert engine.develop(Path("/sample.xmp")) == {name: B_TARGET}


@pytest.mark.parametrize("name", B_NAMES)
@pytest.mark.parametrize("points,expected", [
    (["0, 12", "200, 180", "100, 40", "255, 200"], [0, 12, 200, 180, 100, 40, 255, 200]),
    (["-1, 0", "256, 255"], [-1, 0, 256, 255]),
    ([f"{i}, {i}" for i in range(65)], [n for i in range(65) for n in (i, i)]),
])
def test_b_readonly_noneditable_curve_does_not_poison_scalars(
    engine, mock_output, name, points, expected,
):
    mock_output(encoded({"XMP-crs:Exposure2012": "0.25", f"XMP-crs:{name}": points}))
    result = engine.develop(Path("/sample.xmp"))
    assert result == {"Exposure2012": "0.25", name: expected}
    assert current_params(result) == {"Exposure2012": 0.25, name: expected}


@pytest.mark.parametrize("name", B_NAMES)
@pytest.mark.parametrize("value", [
    "0, 0", [0, 0, 255, 255], [[0, 0], [255, 255]], [], [""], [" "],
    ["0"], ["0, 0, 0"], ["0, NaN"], ["0, 1e999"], ["１, 0"], ["true, 0"],
    ["0, 0", "255, 255", None], {"points": ["0, 0", "255, 255"]},
])
def test_b_exiftool_malformed_points_reject_entire_observation(engine, mock_output, name, value):
    mock_output(encoded({"XMP-crs:Exposure2012": 1, f"XMP-crs:{name}": value}))
    with pytest.raises(ValueError):
        engine.develop(Path("/sample.xmp"))


@pytest.mark.parametrize("value", ["", " ", 0, 1, True, False, None, [], {}])
def test_b_exiftool_name_requires_nonempty_text(engine, mock_output, value):
    mock_output(encoded({"XMP-crs:ToneCurveName2012": value}))
    with pytest.raises(ValueError):
        engine.develop(Path("/sample.xmp"))


@pytest.mark.parametrize("value", ["Linear", "Custom", "Medium Contrast"])
def test_b_exiftool_name_is_readonly_opaque_text(engine, mock_output, value):
    mock_output(encoded({"XMP-crs:ToneCurveName2012": value}))
    assert engine.develop(Path("/sample.xmp")) == {"ToneCurveName2012": value}


@pytest.mark.integration
@pytest.mark.parametrize("name", B_NAMES)
@pytest.mark.parametrize("values", [B_LINEAR, B_TARGET, [0, 12, 200, 180, 100, 40, 255, 200]])
def test_b_real_each_curve_independent_parser_roundtrip(real_engine, tmp_path, name, values):
    path = document(tmp_path, '<rdf:Description c:ToneCurveName2012="Custom">'
                    + b_curve_xml(name, values) + '</rdf:Description>')
    original, stat = path.read_bytes(), path.stat()
    actual = real_engine.develop(path)
    raw = develop_params(read_xmp(path, 16384))["params"]
    assert actual == {name: values, "ToneCurveName2012": "Custom"}
    assert scope_equal(name, xmp_curve(name, raw[name]), actual[name])
    assert path.read_bytes() == original
    assert (path.stat().st_ino, path.stat().st_mtime_ns) == (stat.st_ino, stat.st_mtime_ns)
    assert set(tmp_path.iterdir()) == {path}


@pytest.mark.integration
def test_b_real_four_channels_are_independent_and_name_not_defaulted(real_engine, tmp_path):
    expected = {name: [0, 0, 64 + i, 48 + i, 255, 255] for i, name in enumerate(B_NAMES)}
    path = document(tmp_path, '<rdf:Description>' + ''.join(
        b_curve_xml(name, values) for name, values in expected.items()) + '</rdf:Description>')
    assert real_engine.develop(path) == expected
